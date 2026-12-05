"""Read conversation text from the two hosts' append-only JSONL formats."""

import json


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            item["text"]
            for item in value
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


def _parts(host, row):
    if host == "codex":
        item = row.get("payload") or {}
        if row.get("type") != "response_item":
            return
        if item.get("type") == "message" and item.get("role") in {"user", "assistant"}:
            yield item["role"], _text(item.get("content"))
        elif item.get("type") in {"function_call_output", "custom_tool_call_output"}:
            yield "tool", _text(item.get("output"))
    elif row.get("type") in {"assistant", "user"} and not row.get("isMeta"):
        msg = row.get("message") or {}
        role, content = msg.get("role"), msg.get("content")
        if role not in {"user", "assistant"}:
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


def read_messages(host, stream, end, source):
    """Yield complete messages through the byte boundary observed by the host."""
    while (offset := stream.tell()) < end:
        raw = stream.readline(end - offset)
        if not raw.endswith(b"\n"):
            stream.seek(offset)
            break
        try:
            row = json.loads(raw)
        except (UnicodeError, ValueError):
            continue
        if not isinstance(row, dict) or not row.get("timestamp"):
            continue
        payload = row.get("payload")
        uid = (
            row.get("uuid")
            or (payload.get("id") if isinstance(payload, dict) else None)
            or f"{source}-{offset}"
        )
        for index, (role, content) in enumerate(_parts(host, row)):
            if content:
                yield f"{uid}:{index}", row["timestamp"], role, content, row.get("cwd")


def turn_answer(host, stream, end, turn):
    """Use an assistant answer only if the rollout identifies the stopped turn."""
    stream.seek(0)
    active = answer = None
    while (offset := stream.tell()) < end:
        raw = stream.readline(end - offset)
        if not raw.endswith(b"\n"):
            break
        try:
            row = json.loads(raw)
        except (UnicodeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        payload = row.get("payload")
        if host == "codex" and isinstance(payload, dict):
            if row.get("type") == "turn_context":
                active = payload.get("turn_id")
            if row.get("type") == "event_msg" and payload.get("turn_id") == turn:
                if payload.get("type") in {"task_complete", "turn_complete"} and payload.get(
                    "last_agent_message"
                ):
                    return payload["last_agent_message"]
            if active == turn and payload.get("phase") == "final_answer":
                answer = next(
                    (text for role, text in _parts(host, row) if role == "assistant"), answer
                )
        elif host == "claude-code" and row.get("promptId") == turn:
            answer = next((text for role, text in _parts(host, row) if role == "assistant"), answer)
    return answer
