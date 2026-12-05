"""The model catalog and an OpenAI-compatible provider may disagree."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from spine.config import Settings
from spine.curation.provider import OpenRouterBackgroundProvider
from spine.ids import mint_ulid
from spine.learner.compaction import CompactionLearner


@pytest.mark.parametrize("learner", [False, True], ids=["extractor", "compaction"])
@pytest.mark.parametrize("advertises", [False, True], ids=["catalog", "stale"])
async def test_background_reasoning_model_returns_and_receipts_once(
    monkeypatch, learner, advertises
):
    """A-021 / A-086: a reasoning-model pin must finish a paid memory job and account for it."""
    bodies = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "reasoner",
                            "supported_parameters": ["temperature"] if advertises else [],
                        }
                    ]
                },
            )
        body = json.loads(request.content)
        bodies.append(body)
        if "temperature" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "param": "temperature",
                        "code": "unsupported_value",
                        "message": "Only the default value is supported.",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"cost": 0.001},
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    spend = AsyncMock()
    base = "http://fixture/v1"
    provider = OpenRouterBackgroundProvider(
        api_key="fixture",
        model="reasoner",
        base_url=base,
        spend_service=spend,
    )
    run = mint_ulid()
    try:
        if learner:
            worker = CompactionLearner(
                None,
                principal="owner",
                curator=provider,
                spend=spend,
                embeddings=None,
                settings=Settings(
                    database_url="postgresql+asyncpg://unused",
                    token="fixture",
                    openai_api_key="fixture",
                    chat_base_url=base,
                ),
            )
            assert await worker._call("Replay.", run, [], kind="replay") == {}
        else:
            result = await provider.complete(
                [], model="reasoner", run_uid=run, principal_id="owner", machine_id="test"
            )
            assert result == "{}"
    finally:
        await provider.aclose()
    assert len(bodies) == 1 + advertises
    assert all("usage" not in body and body["model"] == "reasoner" for body in bodies)
    if advertises:
        assert bodies[0] == {**bodies[1], "temperature": 0}
    spend.append.assert_awaited_once()
    (event,) = spend.append.await_args.args[0]
    assert event.provider == "openai"
    assert event.meta.get("omitted_parameter") == ("temperature" if advertises else None)
