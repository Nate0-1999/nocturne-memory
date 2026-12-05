from conftest import TOKEN
from httpx import ASGITransport, AsyncClient


async def test_extraction_without_a_memory_key_names_the_missing_setting(app):
    """ADR-022 keeps failed machine proposals out of review when the extractor has no key."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/v1/conversation-extractions",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "principal_id": "local",
                "host": "editor",
                "thread": "notebook",
                "messages": [{"id": "m1", "role": "assistant", "text": "Copper is conductive."}],
                "reason": "close",
            },
        )
    assert response.status_code == 503, response.text
    assert "SPINE_OPENAI_API_KEY" in response.json()["detail"]


async def test_concurrent_close_and_idle_resume_one_prepared_review(
    memory_app, memory_client, embedding_provider, monkeypatch
):
    """A-096 and ADR-022 preserve each decision if delivery stops after writing a card."""
    import asyncio
    import json

    import pytest
    from conftest import basis_vector

    extractor = memory_app.state.extractor
    calls = []
    body = "The notebook is copper."
    fact = {
        "label": "Notebook",
        "kind": "fact",
        "body": body,
        "keywords": ["notebook", "copper"],
        "source_message_ids": ["a1"],
    }
    embedding_provider.set(body, basis_vector(0))

    class Provider:
        async def resolve_model(self, principal_id, run_uid):
            return "recorded"

        async def complete(self, messages, **context):
            calls.append(context["model"])
            if len(calls) == 1:
                return json.dumps(
                    {
                        "working_summary": "Copper notebook",
                        "open_loops": ["Bind the pages"],
                        "candidates": [dict(fact, label="x" * 75)],
                    }
                )
            if len(calls) == 2:
                return json.dumps(
                    {
                        "working_summary": "Copper notebook",
                        "open_loops": ["Bind the pages"],
                        "candidates": [dict(fact, body="It is copper.")],
                    }
                )
            if len(calls) == 3:
                return json.dumps({"candidates": [dict(fact, source_message_ids=[])]})
            return json.dumps({"verdict": "new", "target_ids": []})

        def finish(self, *args):
            pass

    extractor.provider = Provider()
    path = "/v1/conversation-extractions"
    request = {
        "principal_id": "local",
        "host": "editor",
        "thread": "copper",
        "reason": "close",
        "messages": [{"id": "a1", "role": "assistant", "text": body, "location": "/work/notebook"}],
    }
    deliver = extractor.queue.extract

    async def lost(receipt):
        await deliver(receipt)
        raise ConnectionError("lost after queue commit")

    with monkeypatch.context() as patch:
        patch.setattr(extractor.queue, "extract", lost)
        with pytest.raises(ConnectionError, match="after queue commit"):
            await memory_client.post(path, json=request)
    a, b = await asyncio.gather(
        memory_client.post(path, json=request),
        memory_client.post(path, json=dict(request, reason="idle")),
    )
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    assert sorted([a.json()["already_extracted"], b.json()["already_extracted"]]) == [False, True]
    assert len(calls) == 4
    [card] = a.json()["cards"]
    assert b.json()["cards"][0]["item_uid"] == card["item_uid"]
    assert card["candidate"]["body"] == body
    assert card["candidate"]["origin_location"] == "/work/notebook"
    [drawn] = a.json()["facts"]
    assert drawn["source_message_ids"] == ["a1"] and drawn["outcome"]["status"] == "admitted"


async def test_idle_extracts_the_stored_message_tail_once_even_after_new_journal_events(
    memory_client, memory_app
):
    """A-033 and A-057 let Memory learn from an abandoned, backed-up conversation."""
    import hashlib
    import json
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from spine.extraction.idle import sweep

    thread = str(uuid4())
    old = datetime.now(UTC) - timedelta(days=2)
    messages = [
        dict(
            record_type="message",
            captured_at=old.isoformat(),
            tail_message_id="a1",
            message=dict(message_id="a1", role="assistant", content="The notebook is copper."),
        ),
        dict(
            record_type="thread_location",
            captured_at=datetime.now(UTC).isoformat(),
            current_location="/work",
        ),
    ]
    entries = []
    for sequence, message in enumerate(messages, 1):
        line = json.dumps(dict(thread_id=thread, **message))
        entries.append(
            dict(
                sequence=sequence,
                thread_id=thread,
                journal_line=line,
                sha256=hashlib.sha256(line.encode()).hexdigest(),
            )
        )
    saved = await memory_client.post(
        "/v1/transcripts", json={"principal_id": "local", "records": entries}
    )
    assert saved.status_code == 200

    class Provider:
        calls = []

        async def resolve_model(self, *args):
            return "recorded"

        async def complete(self, messages, **kwargs):
            self.calls.append(messages)
            return json.dumps(dict(working_summary="Copper", open_loops=[], candidates=[]))

        def finish(self, *args):
            pass

    extractor = memory_app.state.extractor
    extractor.provider = Provider()
    await sweep(extractor)
    await sweep(extractor)
    closed = await memory_client.post(
        "/v1/conversation-extractions",
        json=dict(principal_id="local", host="harness", thread=thread, reason="close"),
    )
    assert closed.json()["already_extracted"] and closed.json()["working_summary"] == "Copper"
    [call] = extractor.provider.calls
    assert "The notebook is copper." in call[-1]["content"]


async def test_repaired_facts_keep_sources_and_fit_even_after_three_failed_shortening_rounds():
    """SPEC C.6 preserves an overlong fact and its evidence when the model cannot shorten it."""
    from spine.extraction.facts import ExtractionCandidateDraft, checked_facts
    from spine.tokens import cl100k_token_count

    fact = ExtractionCandidateDraft(
        label="Notebook",
        body="copper " * 200,
        kind="fact",
        keywords=["notebook", "copper"],
        source_message_ids=["m4"],
    )
    attempts = []

    async def repeat(prompt):
        attempts.append(prompt)
        return [fact.model_copy(update={"source_message_ids": []})]

    [saved] = await checked_facts([fact], 128, repeat)
    assert len(attempts) == 3 and "too long" in attempts[0]
    assert saved.source_message_ids == ["m4"] and cl100k_token_count(saved.body) <= 128
