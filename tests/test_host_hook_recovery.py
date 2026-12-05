"""Regressions from the gate's second installed-hook audit."""

import http.client
import io
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from contextlib import closing

import pytest

from spine import host_capture
from spine.host_hook import Hook, dispatch
from spine.host_transcript import read_messages, turn_answer


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIMOS_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("SPINE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SPINE_TOKEN", "scratch")
    monkeypatch.setattr(host_capture, "wake", lambda *_: None)
    calls = []
    card = dict(memory_id="m", label="river", body="river", kind="fact")

    def request(self, path, body=None, timeout=3):
        calls.append((path, body))
        if path.endswith("/prepare"):
            return dict(
                injected=[] if body["prompt"] == "empty" else [card],
                final_block="river",
                injection_id="prepared",
            )
        if path.startswith("/v1/inject/threads/"):
            return dict(
                pending=False,
                prepared=dict(injected=[card], final_block="river"),
                event_sources={"m": "restored"},
            )

    monkeypatch.setattr(Hook, "request", request)

    def emit(name, **fields):
        return dispatch(
            "codex", dict(session_id="s", cwd=str(tmp_path), hook_event_name=name, **fields), 3
        )

    hook = Hook("codex", "s")
    with closing(hook.db):
        yield hook, emit, calls


@pytest.mark.parametrize("damage", ["removed", "shortened", "replaced"])
def test_bad_snapshot_leaves_a_note_and_later_stops_arrive(session, tmp_path, damage):
    """ADR-016 keeps one unreadable snapshot from stranding every later conversation write."""
    hook, emit, calls = session
    path = tmp_path / "rollout"
    path.write_text("old snapshot\n")
    emit("PreCompact", transcript_path=str(path))
    if damage == "removed":
        path.unlink()
    elif damage == "shortened":
        path.write_bytes(b"")
    else:
        path.rename(tmp_path / "old")
        path.write_text("new snapshot\n")
    emit("UserPromptSubmit", prompt="question", turn_id="t")
    emit("Stop", last_assistant_message="answer", turn_id="t")
    for _ in range(2):
        host_capture.drain(hook, "", -1)
    assert [b["assistant_text"] for p, b in calls if p.endswith("/answer")] == ["answer"]
    assert hook.get("capture-error/1") and not hook.pending.exists()


@pytest.mark.parametrize("source", ["resume", "compact"])
def test_each_new_session_start_restores_and_credits_the_visible_block(session, source):
    """SPEC C.4 keeps restored context visible across two starts, including a cut mid-turn."""
    hook, emit, calls = session
    emit("UserPromptSubmit", prompt="q", turn_id="first")
    for _ in range(2):
        assert (
            emit("SessionStart", source=source)["hookSpecificOutput"]["additionalContext"]
            == "river"
        )
    if source == "compact":
        # The next prompt may arrive before the old turn's delayed Stop.
        assert emit("UserPromptSubmit", prompt="next", turn_id="next")
        emit("Stop", turn_id="first", last_assistant_message="river")
        host_capture.drain(hook, "", -1)
        assert [b["injection_id"] for p, b in calls if p.endswith("/answer")] == ["restored"]
    else:
        assert emit("UserPromptSubmit", prompt="again", turn_id="second") is None


@pytest.mark.parametrize("answer", ["reply", None])
def test_empty_selection_never_scans_or_credits(session, tmp_path, monkeypatch, answer):
    """SPEC C.4 gives no answer credit when the host received no memories."""
    hook, emit, calls = session
    path = tmp_path / "rollout"
    path.write_text("{}\n")
    monkeypatch.setattr(host_capture, "turn_answer", lambda *_: pytest.fail("rescanned"))
    emit("UserPromptSubmit", prompt="empty", turn_id="t")
    emit("Stop", turn_id="t", transcript_path=str(path), last_assistant_message=answer)
    host_capture.drain(hook, "", -1)
    assert not [p for p, _ in calls if p.endswith("/answer")]


def test_cuts_without_file_identity_each_keep_their_own_receipt(session):
    """A-051 preserves each compaction notice and close even with no transcript identity."""
    hook, emit, calls = session
    for _ in range(2):
        emit("PreCompact", trigger="auto", transcript_path=None)
        emit("SessionEnd", reason="other")
        emit("SessionStart", source="resume")
    host_capture.drain(hook, "", -1)
    assert len({b["event_uid"] for p, b in calls if p.startswith("/v1/compactions?")}) == 2
    assert hook.db.execute("SELECT count(*) FROM captures WHERE payload IS NULL").fetchone() == (4,)


def test_broken_http_response_does_not_starve_jobs_or_sessions(session, monkeypatch, tmp_path):
    """ADR-016 retries interrupted responses while continuing other jobs and sessions."""
    hook, emit, calls = session
    for turn in ["one", "two"]:
        emit("UserPromptSubmit", prompt=turn, turn_id=turn)
        emit("Stop", turn_id=turn, last_assistant_message=turn)
    dispatch(
        "claude-code", dict(session_id="other", cwd=str(tmp_path), hook_event_name="PreCompact"), 3
    )
    request = hook.request

    def broken(path, body, timeout):
        if path.endswith("/answer") and body["assistant_text"] == "one":
            raise http.client.IncompleteRead(b"")
        return request(path, body, timeout)

    hook.request = broken
    host_capture.send_pending(hook)
    assert [b["assistant_text"] for p, b in calls if p.endswith("/answer")] == ["two"]
    assert any(p.startswith("/v1/compactions?") for p, _ in calls)
    hook.request = request
    host_capture.send_pending(hook)
    assert [b["assistant_text"] for p, b in calls if p.endswith("/answer")] == ["two", "one"]


@pytest.mark.parametrize("host", ["codex", "claude-code"])
def test_invalid_nested_transcript_values_do_not_hide_later_messages(host):
    """ADR-016 keeps later messages when a JSONL payload or message is not an object."""
    rows = [
        dict(type="response_item", payload=["bad"]),
        dict(type="user", message="bad"),
        dict(type="response_item", payload=dict(type="message", role="user", content="valid")),
        dict(type="user", message=dict(role="user", content="valid")),
    ]
    raw = b"".join(
        (json.dumps(dict(r, timestamp="2026-12-05T00:00:00Z")) + "\n").encode() for r in rows
    )
    assert [m[3] for m in read_messages(host, io.BytesIO(raw), len(raw), "file")] == ["valid"]


@pytest.mark.parametrize("host", ["codex", "claude-code"])
def test_turn_answer_keeps_all_text_and_ignores_empty_or_other_turns(host):
    """SPEC C.4 credits the entire final answer from the requested rollout turn."""
    rows = []
    for turn, parts in [
        ("target", ["left", "", "right"]),
        ("target", ["last"]),
        ("target", [""]),
        ("other", ["later"]),
    ]:
        content = [dict(type="text", text=t) for t in parts]
        if host == "codex":
            rows.extend(
                [
                    dict(type="turn_context", payload=dict(turn_id=turn)),
                    dict(
                        type="response_item",
                        payload=dict(
                            type="message", phase="final_answer", role="assistant", content=content
                        ),
                    ),
                ]
            )
        else:
            rows.append(
                dict(
                    type="assistant", promptId=turn, message=dict(role="assistant", content=content)
                )
            )
    raw = ("\n".join(map(json.dumps, rows)) + "\n").encode()
    assert turn_answer(host, io.BytesIO(raw), len(raw), "target") == "left\nright\nlast"


@pytest.mark.parametrize("problem", ["url-null", "principal-empty", "whitespace", "huge-timeout"])
def test_bad_settings_never_interrupt_the_host(tmp_path, problem):
    """Invariant 14 requires a clean silent exit even for malformed profile data or deadlines."""
    env = {k: v for k, v in os.environ.items() if k not in {"SPINE_URL", "SPINE_TOKEN"}}
    env.update(HOME=str(tmp_path), OSIMOS_HOME=str(tmp_path))
    entries = dict(
        SPINE_URL=None if problem == "url-null" else "http://127.0.0.1:1",
        SPINE_TOKEN="test",
        PRINCIPAL_ID="" if problem == "principal-empty" else "local",
    )
    profile = tmp_path / "env"
    profile.write_text(
        ("  \n" if problem == "whitespace" else "")
        + "\n".join(f"{k}={json.dumps(v)}" for k, v in entries.items())
    )
    profile.chmod(0o600)
    if problem == "huge-timeout":
        env["OSIMOS_HOOK_TIMEOUT_SECONDS"] = "1e308"
    result = subprocess.run(
        [sys.executable, "-m", "spine.host_hook", "codex"],
        input=json.dumps(
            dict(
                hook_event_name="SessionStart", source="startup", session_id="s", cwd=str(tmp_path)
            )
        ),
        text=True,
        env=env,
        capture_output=True,
        timeout=5,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (tmp_path / "hooks").exists() == (problem in {"whitespace", "huge-timeout"})


@pytest.mark.parametrize("path_kind", ["empty-path", "late-file", "zero-bytes"])
def test_stop_keeps_the_event_exchange_when_transcript_has_no_messages(
    session, tmp_path, path_kind
):
    """ADR-016 preserves known conversation text before the transcript writer flushes."""
    hook, emit, calls = session
    path = tmp_path / "transcript"
    value = "" if path_kind == "empty-path" else str(path)
    if path_kind == "zero-bytes":
        path.touch()
    emit("UserPromptSubmit", prompt="question", turn_id="t", transcript_path=value)
    if path_kind == "late-file":
        path.touch()
    emit("Stop", turn_id="t", last_assistant_message="answer", transcript_path=value)
    host_capture.drain(hook, "", -1)
    messages = [
        json.loads(r["journal_line"]).get("message")
        for p, b in calls
        if p == "/v1/transcripts"
        for r in b["records"]
    ]
    assert [m["content"] for m in messages if m] == ["question", "answer"]


def test_unidentified_stop_uses_the_active_turn(session):
    """SPEC C.4 preserves the answer receipt when the host omits the Stop turn ID."""
    hook, emit, calls = session
    emit("UserPromptSubmit", prompt="question", turn_id="t")
    emit("Stop", last_assistant_message="river")
    host_capture.drain(hook, "", -1)
    assert [b["injection_id"] for p, b in calls if p.endswith("/answer")] == ["prepared"]


def test_foreground_deadline_on_a_silent_listener(tmp_path):
    """Invariant 14 releases the prompt when a live server accepts but never responds."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        env = dict(
            os.environ,
            HOME=str(tmp_path),
            OSIMOS_HOME=str(tmp_path),
            SPINE_TOKEN="test",
            SPINE_URL=f"http://127.0.0.1:{sock.getsockname()[1]}",
            OSIMOS_HOOK_TIMEOUT_SECONDS="0.15",
        )
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-m", "spine.host_hook", "codex"],
            env=env,
            capture_output=True,
            input=json.dumps(
                dict(
                    hook_event_name="UserPromptSubmit",
                    session_id="s",
                    cwd=str(tmp_path),
                    turn_id="t",
                    prompt="q",
                )
            ).encode(),
            timeout=2,
        )
        assert 0.14 <= time.monotonic() - started < 1.5
        assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")


@pytest.mark.parametrize("host", ["codex", "claude-code"])
def test_print_config_quotes_the_installed_path_for_each_event(tmp_path, monkeypatch, capsys, host):
    """Invariant 14 lets hosts with a minimal PATH run the installed callbacks."""
    from spine.host_hook import main

    script = tmp_path / "my venv" / "osimos-memory-hook"
    monkeypatch.setattr(os, "umask", lambda _: None)
    monkeypatch.setattr(sys, "argv", [str(script), "--print-config", host])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    main()
    hooks = json.loads(capsys.readouterr().out)["hooks"]
    assert set(hooks) == {"SessionStart", "UserPromptSubmit", "Stop", "PreCompact", "SessionEnd"}
    for groups in hooks.values():
        [group] = groups
        [handler] = group["hooks"]
        assert shlex.split(handler["command"]) == [str(script), host]
        assert handler["timeout"] == 5


def test_lagging_rollout_fills_each_message_once_as_the_file_catches_up(session, tmp_path):
    """ADR-016 preserves a partial exchange once, including identical words in the next turn."""
    hook, emit, calls = session
    path = tmp_path / "rollout"

    def append(row):
        with path.open("a") as stream:
            print(json.dumps(dict(row, timestamp="2026-12-05T00:00:00Z")), file=stream)

    def message(role, text):
        append(dict(type="response_item", payload=dict(type="message", role=role, content=text)))

    for turn in ["one", "two"]:
        emit("UserPromptSubmit", prompt="again", turn_id=turn, transcript_path=str(path))
        append(dict(type="turn_context", payload=dict(turn_id=turn)))
        message("user", "again")
        emit("Stop", turn_id=turn, last_assistant_message="answer", transcript_path=str(path))
        host_capture.drain(hook, "", -1)
        content = [
            json.loads(r["journal_line"]).get("message")
            for p, b in calls
            if p == "/v1/transcripts"
            for r in b["records"]
        ]
        assert [m["content"] for m in content if m] == ["again", "answer"] * (
            1 if turn == "one" else 2
        )
        message("assistant", "answer")
    emit("SessionEnd", transcript_path=str(path))
    host_capture.drain(hook, "", -1)
    assert (
        sum(
            '"record_type": "message"' in r["journal_line"]
            for p, b in calls
            if p == "/v1/transcripts"
            for r in b["records"]
        )
        == 4
    )
