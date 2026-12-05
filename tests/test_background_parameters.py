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


@pytest.mark.parametrize(
    "error,omitted",
    [
        ({"message": "`temperature` may only be set to 1 when thinking is enabled"}, "temperature"),
        (
            {
                "metadata": {
                    "raw": json.dumps(
                        {
                            "error": {
                                "message": "`temperature` may only be set to 1 "
                                "when thinking is enabled"
                            }
                        }
                    )
                }
            },
            "temperature",
        ),
        ({"message": "This model does not support tool usage"}, None),
        ({"message": "Unknown parameter: 'usage'"}, "usage"),
        ({"param": "usage", "code": "unsupported_parameter"}, "usage"),
        ({"message": "o3-mini does not support 'temperature'"}, "temperature"),
        ({"message": "Model 'gpt-5-nano' does not support 'temperature'"}, "temperature"),
        ({"message": "Provider does not support 'usage'"}, "usage"),
        ({"param": "", "message": "Unsupported parameter: temperature"}, "temperature"),
        ({"param": "Temperature", "code": "unsupported_value"}, "temperature"),
        ({"message": "Usage is not supported on this billing tier"}, None),
        ({"message": "Only the default (1) value is supported for 'temperature'."}, "temperature"),
        ({"message": "The `temperature` parameter is not supported by this model."}, "temperature"),
        ({"message": "The temperature parameter is not supported by this model."}, "temperature"),
        ({"message": "Unsupported parameter: 'top_p'"}, None),
    ],
    ids=[
        "anthropic",
        "wrapped",
        "tool-usage",
        "named-usage",
        "structured-usage",
        "o3-mini",
        "quoted-model",
        "provider",
        "empty-param",
        "mixed-case-param",
        "billing-tier",
        "default-only",
        "quoted-label",
        "bare-label",
        "unsent-field",
    ],
)
async def test_learner_retries_only_the_identified_field(monkeypatch, error, omitted):
    """A-086 / F169: retry a provider refusal without dropping unrelated accounting fields."""
    bodies = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": "model", "supported_parameters": ["temperature"]}]}
            )
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(400, json={"error": error})
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    spend = AsyncMock()
    curator = OpenRouterBackgroundProvider(
        api_key="fixture", model="openrouter:model", spend_service=spend
    )
    worker = CompactionLearner(
        None,
        principal="owner",
        curator=curator,
        embeddings=None,
        spend=spend,
        settings=Settings(
            database_url="postgresql+asyncpg://unused", token="fixture", openai_api_key="fixture"
        ),
    )
    try:
        if omitted:
            assert await worker._call("Replay.", mint_ulid(), [], kind="replay") == {}
            assert omitted not in bodies[1] and bodies[0] == {
                **bodies[1],
                omitted: bodies[0][omitted],
            }
            assert spend.append.await_args.args[0][0].meta["omitted_parameter"] == omitted
        else:
            with pytest.raises(httpx.HTTPStatusError):
                await worker._call("Replay.", mint_ulid(), [], kind="replay")
            assert len(bodies) == 1
            spend.append.assert_not_awaited()
        assert bodies[0]["usage"] == {"include": True}
    finally:
        await curator.aclose()


@pytest.mark.parametrize("failure", ["404", "timeout"])
async def test_unavailable_catalog_cools_down_and_recovers(monkeypatch, failure):
    """A-021: an offline catalog cannot stall every fact or force a rejected sampling value."""
    from spine.model_policy import OpenRouterCatalogClient

    clock = [100.0]
    lookups = []
    clients = []

    def respond(request):
        lookups.append(request.url.path)
        if len(lookups) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("catalog unavailable")
            return httpx.Response(404)
        return httpx.Response(
            200, json={"data": [{"id": "model", "supported_parameters": ["temperature"]}]}
        )

    client_type = httpx.AsyncClient

    def make_client(**kw):
        client = client_type(transport=httpx.MockTransport(respond), **kw)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    catalog = OpenRouterCatalogClient("fixture", monotonic=lambda: clock[0])
    try:
        first = await catalog.parameters_for("model")
        second = await catalog.parameters_for("model")
        assert lookups == ["/api/v1/models"]
        assert first == second == frozenset()
        clock[0] += 61
        assert await catalog.parameters_for("model") == {"temperature"}
        assert len(lookups) == 2
    finally:
        await catalog.aclose()
    assert clients and all(client.is_closed for client in clients)


@pytest.mark.parametrize("kind", ["absent", "selector", "different-url", "different-key"])
async def test_learner_uses_its_own_endpoint_and_key(monkeypatch, kind):
    """A-021: curator selection must never send compaction traffic or spend to its credential."""
    from types import SimpleNamespace

    seen = []

    def respond(request):
        seen.append((request.url.host, request.headers["Authorization"]))
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        assert json.loads(request.content)["model"] == (
            "configured" if kind == "absent" else "selected"
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw)
    )
    base = "http://learner.test/v1"
    spend = AsyncMock()
    curator = None
    if kind == "selector":
        curator = SimpleNamespace(resolve_model=AsyncMock(return_value="selected"))
    elif kind.startswith("different"):
        curator = OpenRouterBackgroundProvider(
            api_key="other-key",
            model="selected",
            spend_service=spend,
            base_url="http://other.test/v1" if kind == "different-url" else base,
        )
    worker = CompactionLearner(
        None,
        principal="owner",
        curator=curator,
        embeddings=None,
        spend=spend,
        settings=Settings(
            database_url="postgresql+asyncpg://unused",
            token="fixture",
            chat_model="configured",
            chat_base_url=base,
            openai_api_key="learner-key",
        ),
    )
    try:
        assert await worker._call("Replay.", mint_ulid(), [], kind="replay") == {}
        assert seen == [("learner.test", "Bearer learner-key")] * 2
    finally:
        if isinstance(curator, OpenRouterBackgroundProvider):
            await curator.aclose()


async def test_policy_catalog_keeps_its_credential_and_closes(monkeypatch):
    """A-021: a non-pinned background role needs its authenticated broker catalog."""
    requests = []
    clients = []
    client_type = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        return httpx.Response(404)

    def make_client(**kwargs):
        client = client_type(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    policy = AsyncMock()
    policy.read.return_value = "max"
    provider = OpenRouterBackgroundProvider(
        api_key="fixture", model="openrouter:model", spend_service=AsyncMock(), policy=policy
    )
    try:
        assert await provider.resolve_model("owner", mint_ulid()) == "model"
    finally:
        await provider.aclose()
    assert {r.url.path for r in requests} == {"/api/v1/benchmarks", "/api/v1/models"}
    assert all(r.headers.get("Authorization") == "Bearer fixture" for r in requests)
    assert all(client.is_closed for client in clients)
