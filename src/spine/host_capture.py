"""Deliver host transcript boundaries after returning control to the host."""

import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from spine.host_hook import Hook
from spine.host_transcript import read_messages, turn_answer
from spine.ids import mint_ulid


def wake(hook, identity="", fd=None):
    # Pin the destination across a profile switch. Credentials stay in the child environment.
    env = dict(
        os.environ,
        SPINE_URL=hook.url,
        SPINE_TOKEN=hook.token,
        PRINCIPAL_ID=hook.principal,
        MACHINE_ID=hook.machine,
    )
    subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-m",
            "spine.host_capture",
            hook.host,
            hook.session,
            identity,
            str(fd if fd is not None else -1),
        ],
        pass_fds=() if fd is None else (fd,),
        env=env,
        cwd=hook.directory,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def enqueue(hook, event, turn):
    stream = None
    try:
        path = event.get("transcript_path")
        if path and Path(path).is_absolute():
            try:
                stream = open(path, "rb")
            except FileNotFoundError:
                pass
        source, end = "", 0
        if stream:
            found = os.fstat(stream.fileno())
            if not stat.S_ISREG(found.st_mode):
                return
            source, end = f"{found.st_dev}-{found.st_ino}", found.st_size
        name = event["hook_event_name"]
        answer = event.get("last_assistant_message") if name == "Stop" else None
        key = json.dumps(
            [name, turn, source, end, answer, event.get("trigger"), event.get("reason")]
        )
        identity = hashlib.sha256(key.encode()).hexdigest()
        payload = dict(
            name=name,
            path=path,
            source=source,
            end=end,
            cwd=str(Path(event["cwd"]).resolve()),
            answer=answer,
            sources=hook.get("receipt/" + turn, {}) if turn else {},
            prompt=hook.get("prompt/" + turn) if turn and name == "Stop" and not stream else None,
            turn=turn,
            timestamp=datetime.now(UTC).isoformat(),
        )
        with hook.db:
            row = hook.db.execute(
                "INSERT OR IGNORE INTO captures(identity,payload,notice) VALUES(?,?,?)",
                (identity, json.dumps(payload), mint_ulid()),
            )
            if row.rowcount:
                hook.pending.parent.mkdir(mode=0o700, exist_ok=True)
                hook.pending.write_text(json.dumps([hook.host, hook.session]))
                if name in {"PreCompact", "SessionEnd"}:
                    hook.put("restored", None)
                if (turn and hook.get("active") == turn and name == "Stop") or name == "SessionEnd":
                    hook.put("active", None)
                    hook.put("restored", None)
                if name == "Stop" and turn:
                    hook.db.execute("DELETE FROM state WHERE key=?", ("prompt/" + turn,))
        wake(hook, identity, stream.fileno() if stream else None)
    finally:
        if stream:
            stream.close()


def stage(hook, job, event, fd):
    """Freeze new lines and the event's tail in one local transaction before networking."""
    source = event["source"]
    cursor = hook.get("offset/" + source, 0)
    db = hook.db
    cwd = Path(event["cwd"])
    project = hook.project(cwd)
    tail = hook.get("tail")
    with db:

        def record(mid, stamp, data):
            line = json.dumps(
                dict(thread_id=hook.thread, captured_at=stamp, **data), ensure_ascii=False
            )
            return db.execute(
                "INSERT OR IGNORE INTO journal(mid,line) VALUES (?,?)", (mid, line)
            ).rowcount

        def message(mid, stamp, role, content, location):
            nonlocal tail
            entry = dict(
                message_id=mid,
                parentId=tail,
                role=role,
                content=content,
                location=location or str(cwd),
            )
            if record(
                mid,
                stamp,
                dict(
                    record_type="message",
                    message=entry,
                    tail_message_id=mid,
                    host=hook.host,
                    session_id=hook.session,
                ),
            ):
                tail = mid

        if not db.execute("SELECT 1 FROM journal LIMIT 1").fetchone():
            record(
                "",
                event["timestamp"],
                dict(
                    record_type="thread_context",
                    current_location=str(cwd),
                    project_key=str(project),
                    host=hook.host,
                    session_id=hook.session,
                ),
            )
        find_answer = (
            event["name"] == "Stop" and event["sources"] and not event["answer"] and event["turn"]
        )
        if event["end"] > cursor or (find_answer and event["end"]):
            with (
                os.fdopen(os.dup(fd), "rb") if fd is not None else open(event["path"], "rb")
            ) as stream:
                info = os.fstat(stream.fileno())
                if f"{info.st_dev}-{info.st_ino}" != source or info.st_size < event["end"]:
                    raise OSError("transcript changed before capture")
                if find_answer:
                    event["answer"] = turn_answer(hook.host, stream, event["end"], event["turn"])
                stream.seek(cursor)
                for mid, stamp, role, content, location in read_messages(
                    hook.host, stream, event["end"], source
                ):
                    message(mid, stamp, role, content, location)
                hook.put("offset/" + source, stream.tell())
        elif not source and event["name"] == "Stop" and event["turn"]:
            if event["prompt"]:
                stamp, content = event["prompt"]
                message(event["turn"] + ":user", stamp, "user", content, cwd.as_posix())
            if event["answer"]:
                message(
                    event["turn"] + ":assistant",
                    event["timestamp"],
                    "assistant",
                    event["answer"],
                    cwd.as_posix(),
                )
        hook.put("tail", tail)
        boundary = db.execute("SELECT MAX(seq) FROM journal").fetchone()[0]
        db.execute(
            "UPDATE captures SET boundary=?,payload=? WHERE id=?",
            (boundary, json.dumps(event), job),
        )


def upload(hook):
    while True:
        rows = hook.db.execute(
            "SELECT seq,line FROM journal WHERE line IS NOT NULL ORDER BY seq LIMIT 100"
        ).fetchall()
        if not rows:
            return
        records = [
            dict(
                sequence=seq,
                thread_id=hook.thread,
                journal_line=line,
                sha256=hashlib.sha256(line.encode()).hexdigest(),
            )
            for seq, line in rows
        ]
        hook.request(
            "/v1/transcripts", dict(principal_id=hook.principal, records=records), timeout=10
        )
        with hook.db:
            hook.db.execute("UPDATE journal SET line=NULL WHERE seq<=?", (rows[-1][0],))


def deliver(hook, row):
    job, raw, boundary, notice, answered, notified = row
    event = json.loads(raw)
    name = event["name"]
    if not answered and name == "Stop" and event["answer"]:
        for batch, members in event["sources"].items():
            hook.request(
                "/v1/inject/answer",
                dict(injection_id=batch, memory_ids=members, assistant_text=event["answer"]),
                timeout=10,
            )
        with hook.db:
            hook.db.execute("UPDATE captures SET answered=1 WHERE id=?", (job,))
    if not notified and name == "PreCompact":
        hook.request(
            "/v1/compactions?" + urlencode({"principal_id": hook.principal}),
            dict(event_uid=notice, thread_id=hook.thread),
            timeout=10,
        )
        with hook.db:
            hook.db.execute("UPDATE captures SET notified=1 WHERE id=?", (job,))
    if name in {"PreCompact", "SessionEnd"}:
        tail = hook.db.execute("SELECT mid FROM journal WHERE seq=?", (boundary,)).fetchone()[0]
        if tail:
            hook.request(
                "/v1/conversation-extractions",
                dict(
                    principal_id=hook.principal,
                    host=hook.host,
                    thread=hook.session,
                    reason="close" if name == "SessionEnd" else "compaction",
                    tail=tail,
                    machine_id=hook.machine,
                ),
                timeout=1800,
            )
    with hook.db:
        hook.db.execute("UPDATE captures SET payload=NULL WHERE id=?", (job,))


def drain(hook, identity, fd):
    with (hook.directory / "capture.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        hook.db.execute(
            "CREATE TABLE IF NOT EXISTS journal(seq INTEGER PRIMARY KEY,mid TEXT UNIQUE,line TEXT)"
        )
        for job, key, raw in hook.db.execute(
            "SELECT id,identity,payload FROM captures WHERE boundary IS NULL ORDER BY id"
        ).fetchall():
            stage(hook, job, json.loads(raw), fd if key == identity and fd >= 0 else None)
    with (hook.directory / "send.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        upload(hook)
        pending = hook.db.execute("""
            SELECT id,payload,boundary,notice,answered,notified FROM captures
            WHERE payload IS NOT NULL AND boundary IS NOT NULL ORDER BY id
        """).fetchall()
        for row in pending:
            with suppress(OSError, ValueError):
                deliver(hook, row)
        with hook.db:
            hook.db.execute("BEGIN IMMEDIATE")
            if not hook.db.execute(
                "SELECT 1 FROM captures WHERE payload IS NOT NULL LIMIT 1"
            ).fetchone():
                hook.pending.unlink(missing_ok=True)


def send_pending(hook, identity="", fd=-1):
    with suppress(OSError, ValueError, sqlite3.Error):
        drain(hook, identity, fd)
    for marker in hook.pending.parent.glob("*"):
        if marker != hook.pending:
            with suppress(OSError, ValueError, sqlite3.Error):
                other = Hook(*json.loads(marker.read_text()))
                with closing(other.db):
                    drain(other, "", -1)


if __name__ == "__main__":
    os.umask(0o077)
    with suppress(OSError, ValueError, sqlite3.Error):
        instance = Hook(sys.argv[1], sys.argv[2])
        with closing(instance.db):
            send_pending(instance, sys.argv[3], int(sys.argv[4]))
