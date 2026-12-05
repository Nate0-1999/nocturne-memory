"""Read conversation text from the two hosts' append-only JSONL formats."""

import json
from datetime import datetime


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            item["text"]
            for item in value
            if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"]
        )
    return ""


def _parts(host, row):
    if host == "codex":
        item = row.get("payload") or {}
        if row.get("type") != "response_item" or not isinstance(item, dict):
            return
        if item.get("type") == "message" and item.get("role") in ("user", "assistant"):
            yield item["role"], _text(item.get("content"))
        elif item.get("type") in ("function_call_output", "custom_tool_call_output"):
            yield "tool", _text(item.get("output"))
    elif row.get("type") in ("assistant", "user") and not row.get("isMeta"):
        msg = row.get("message") or {}
        if not isinstance(msg, dict):
            return
        role, content = msg.get("role"), msg.get("content")
        if role not in ("user", "assistant"):
            return
        if isinstance(content, str):
            yield role, content
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    yield role, _text(part.get("text"))
                elif part.get("type") == "tool_result":
                    yield "tool", _text(part.get("content"))


def read_rows(stream, end):
    """Leave an unfinished line for the next capture."""
    while (offset := stream.tell()) < end:
        raw = stream.readline(end - offset)
        if not raw.endswith(b"\n"):
            stream.seek(offset)
            break
        try:
            row = json.loads(raw)
        except (UnicodeError, ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            yield offset, row


def row_messages(host, row, position):
    stamp = row.get("timestamp")
    if not isinstance(stamp, str):
        return
    try:
        if datetime.fromisoformat(stamp).tzinfo is None:
            return
    except ValueError:
        return
    cwd = row.get("cwd")
    payload = row.get("payload")
    uid = row.get("uuid") or (payload.get("id") if isinstance(payload, dict) else None) or position
    for index, (role, content) in enumerate(_parts(host, row)):
        if content:
            mid = f"{uid}:{index}"
            try:
                mid.encode()
                content.encode()
                if isinstance(cwd, str):
                    cwd.encode()
            except UnicodeEncodeError:
                continue
            yield mid, stamp, role, content, cwd if isinstance(cwd, str) else None


def read_messages(host, stream, end, source):
    """Read native messages through a captured byte boundary."""
    for offset, row in read_rows(stream, end):
        yield from row_messages(host, row, f"{source}-{offset}")


def turn_answer(host, stream, end, turn):
    """Use an assistant answer only if the rollout identifies the stopped turn."""
    stream.seek(0)
    active = None
    parts = []
    for _, row in read_rows(stream, end):
        payload = row.get("payload")
        if host == "codex" and isinstance(payload, dict):
            if row.get("type") == "turn_context":
                active = payload.get("turn_id")
            if row.get("type") == "event_msg" and payload.get("turn_id") == turn:
                if (
                    payload.get("type") in ("task_complete", "turn_complete")
                    and isinstance(payload.get("last_agent_message"), str)
                    and payload["last_agent_message"].strip()
                ):
                    return payload["last_agent_message"]
            if active != turn or payload.get("phase") != "final_answer":
                continue
        elif host != "claude-code" or row.get("promptId") != turn:
            continue
        parts.extend(
            text for role, text in _parts(host, row) if role == "assistant" and text.strip()
        )
    return "\n".join(parts) or None
