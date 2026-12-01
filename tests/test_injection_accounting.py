"""Real PostgreSQL consequences of counting prompt use (SPEC C.2/C.4, SD-157)."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import TOKEN, basis_vector
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from test_commit_feedback_api import _insert_event
from test_inject_api import _insert_memory, _prepare_body
from test_memory_api import _patch_body

from spine.curation.contracts import CuratorVerdictDraft
from spine.curation.diagnostics import HealthReportBuilder
from spine.curation.service import CuratorService
from spine.db.models import MemoryRevision, MemoryUnit
from spine.ids import mint_ulid
from spine.inject.decisions import DecisionStateError
from spine.inject.service import ScorerConfigurationError

PROMPT = "Inspect the release checklist"
BODY = "Verify the wheel before release."


@pytest.fixture
async def subject(memory_session_factory, embedding_provider):
    mid = uuid4()
    embedding_provider.set(PROMPT, basis_vector(0)).set(BODY, basis_vector(0))
    await _insert_memory(
        memory_session_factory,
        memory_id=mid,
        label="Checklist",
        body=BODY,
        embedding=basis_vector(0),
        pin=True,
        updated_at=datetime.now(UTC) - timedelta(days=365),
    )
    return mid


async def prepare(client, mid):
    response = await client.post("/v1/inject/prepare", json=_prepare_body(prompt=PROMPT))
    response.raise_for_status()
    return next(card for card in response.json()["injected"] if card["memory_id"] == str(mid))


@pytest.mark.parametrize("action", ["keyword_repair", "retire", "split", "contradict"])
async def test_active_proposal_survives_prepare(
    action, subject, memory_client, memory_app, memory_session_factory, embedding_provider
):
    """SPEC C.4: an unchanged active target must still accept its curator proposal."""
    ids = [subject]
    proposal = {}
    if action == "contradict":
        other = uuid4()
        await _insert_memory(
            memory_session_factory,
            memory_id=other,
            label="Exception",
            body="Use a source release.",
            embedding=basis_vector(1),
        )
        ids.append(other)
    elif action == "split":
        children = [
            {"label": word, "body": f"Verify the {word}.", "keywords": ["release", word]}
            for word in ("wheel", "archive")
        ]
        for axis, child in enumerate(children, start=1):
            embedding_provider.set(child["body"], basis_vector(axis))
        proposal["children"] = children
    elif action == "keyword_repair":
        proposal["keywords"] = ["release", "wheel"]
    card = await memory_app.state.queue_service.enqueue_curator(
        run_uid=mint_ulid(),
        finding_uid=mint_ulid(),
        principal_id="owner",
        machine_id="test",
        action=action,
        memory_ids=ids,
        proposal=proposal,
    )
    await prepare(memory_client, subject)
    result = await memory_client.post(
        f"/v1/approval-queue/{card.item_uid}/decisions",
        json={
            "decision": "approve",
            "approval_mode": "explicit",
            "actor_class": "human",
            "machine_id": "test",
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["card"]["state"] == "approved"


async def test_prepare_does_not_hide_staleness(subject, memory_client, memory_session_factory):
    """SPEC C.4: repeated use cannot refresh the time feature or clear the stale finding."""
    reports = HealthReportBuilder(memory_session_factory, duplicate_floor=0.95)
    before = await reports.build("owner")
    first = await prepare(memory_client, subject)
    second = await prepare(memory_client, subject)
    after = await reports.build("owner")
    assert first["features"]["time"] < 0.001 and second["features"]["time"] < 0.001
    assert {f.kind: f.fingerprint for f in before.findings} == {
        f.kind: f.fingerprint for f in after.findings
    }
    assert any(f.kind == "stale" for f in after.findings)


async def test_edit_open_before_prepare(subject, memory_client):
    """SPEC C.4: prepare cannot invalidate an open content edit."""
    graph = await memory_client.post(
        "/v1/memory-graph/query", json={"principal_id": "owner", "memory_ids": [str(subject)]}
    )
    revision = graph.json()["nodes"][0]["memory"]["revision"]
    await prepare(memory_client, subject)
    patched = await memory_client.patch(
        f"/v1/memories/{subject}", json=_patch_body(revision, label="New checklist")
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["revision"] == revision + 1


async def test_palace_trigger_refuses_injection_as_a_change(subject, memory_client, tmp_path):
    """SPEC C.4: the graph cursor must not allow a false Palace workflow run claim."""

    async def cursor():
        graph = await memory_client.post(
            "/v1/memory-graph/query", json={"principal_id": "owner", "memory_ids": None}
        )
        # The persisted Palace trigger hashes the graph's (id, head revision) pairs.
        revisions = sorted(
            (node["memory"]["memory_id"], node["memory"]["revision"])
            for node in graph.json()["nodes"]
        )
        return hashlib.sha256(json.dumps(revisions).encode()).hexdigest()

    owner = {"principal_id": "owner", "machine_id": "test"}
    path = f"/v1/jobs/{mint_ulid()}"
    job = await memory_client.put(
        path,
        json={
            **owner,
            "definition": {
                "name": "Check",
                "prompt": "Check release",
                "folder": str(tmp_path),
                "model_policy": "auto",
                "budget_usd": "0.01",
                "exit_condition": "Checked",
                "trigger": "palace",
            },
            "expected_revision": 0,
            "trigger_cursor": await cursor(),
        },
    )
    job.raise_for_status()
    await prepare(memory_client, subject)
    claim = await memory_client.post(
        path + "/runs",
        json={
            **owner,
            "expected_revision": 1,
            "run_id": mint_ulid(),
            "thread_id": str(uuid4()),
            "trigger_key": "change",
            "trigger_cursor": await cursor(),
        },
    )
    assert claim.status_code == 409, claim.text
    assert "No new trigger event" in claim.text


@pytest.mark.parametrize("interleave", ["prepare", "delete"])
async def test_reinforce_reads_the_locked_head(
    interleave, subject, memory_client, memory_session_factory, embedding_provider, monkeypatch
):
    """SPEC C.4: a reinforcement embedding can overlap either an injection or loss of its head."""
    embed = embedding_provider.embed

    async def during_embedding(texts):
        if list(texts) == [BODY]:
            if interleave == "prepare":
                await prepare(memory_client, subject)
            else:
                async with memory_session_factory.begin() as session:
                    await session.execute(
                        delete(MemoryRevision).where(MemoryRevision.memory_id == subject)
                    )
                    await session.execute(delete(MemoryUnit).where(MemoryUnit.id == subject))
        return await embed(texts)

    monkeypatch.setattr(embedding_provider, "embed", during_embedding)
    response = await memory_client.patch(
        f"/v1/memories/{subject}", json=_patch_body(1, body=BODY, reason="remember/reinforce")
    )
    if interleave == "delete":
        assert (
            response.status_code == 404
            and response.json()["detail"] == f"Memory {subject} does not exist."
        )
    else:
        assert response.status_code == 200, response.text
        stats = response.json()["stats"]
        assert stats["injections"] == stats["reinforcements"] == 1


@pytest.mark.parametrize("count", ["bad", True, -1])
@pytest.mark.parametrize("action", ["prepare", "add_back"])
async def test_existing_count_error_contract(
    action, count, subject, memory_app, memory_client, memory_session_factory
):
    """SPEC C.4: preserve existing service exceptions, HTTP responses and atomic rollback."""
    async with memory_session_factory.begin() as session:
        unit = await session.get(MemoryUnit, subject)
        unit.stats = {**unit.stats, "injections": count}
    if action == "prepare":
        path = "/v1/inject/prepare"
        body = _prepare_body(prompt=PROMPT)
        error = ScorerConfigurationError
    else:
        iid = uuid4()
        await _insert_event(
            memory_session_factory,
            injection_id=iid,
            memory_id=subject,
            rank=1,
            shown_as="near_miss",
            event_seed=12,
            label="Checklist",
            body=BODY,
        )
        path = "/v1/inject/commit"
        body = {"injection_id": str(iid), "added_back": [str(subject)], "removed": []}
        error = DecisionStateError
    async with AsyncClient(
        transport=ASGITransport(app=memory_app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as wire:
        result = await wire.post(path, json=body)
    if action == "prepare" and count == -1:
        assert result.status_code == 200, result.text
        async with memory_session_factory() as session:
            assert (await session.get(MemoryUnit, subject)).stats["injections"] == 0
    else:
        assert (
            result.status_code == 500
            and result.json()["detail"] == "The request could not be completed."
        )
        with pytest.raises(error):
            await memory_client.post(path, json=body)
        async with memory_session_factory() as session:
            assert (await session.get(MemoryUnit, subject)).stats["injections"] == count
            assert await session.scalar(select(func.count()).select_from(MemoryRevision)) == 1


async def test_injection_clock_step_back_keeps_latest_use(
    subject, memory_client, memory_session_factory
):
    """SPEC C.4: a database-clock correction must not regress a valid last-use time."""
    future = datetime.now(UTC) + timedelta(seconds=60)
    async with memory_session_factory.begin() as session:
        unit = await session.get(MemoryUnit, subject)
        unit.stats = {**unit.stats, "last_injected_at": future.isoformat()}
    await prepare(memory_client, subject)
    async with memory_session_factory() as session:
        unit = await session.get(MemoryUnit, subject)
        assert unit.stats["last_injected_at"] == future.isoformat()
        assert unit.stats["injections"] == 1


async def test_prepare_retries_after_physical_deletion(
    subject, memory_client, memory_session_factory, monkeypatch
):
    """SPEC C.4: a head deleted after the snapshot cannot leave a phantom injection."""
    from spine.inject import service

    original = service._load_candidates
    seen = []

    async def delete_after_read(*args, **kwargs):
        candidates = await original(*args, **kwargs)
        seen.append([entry.memory_id for pool in candidates for entry in pool])
        if len(seen) == 1:
            async with memory_session_factory.begin() as session:
                await session.execute(
                    delete(MemoryRevision).where(MemoryRevision.memory_id == subject)
                )
                await session.execute(delete(MemoryUnit).where(MemoryUnit.id == subject))
        return candidates

    monkeypatch.setattr(service, "_load_candidates", delete_after_read)
    response = await memory_client.post("/v1/inject/prepare", json=_prepare_body(prompt=PROMPT))
    response.raise_for_status()
    assert seen == [[subject], []]
    assert response.json()["injected"] == []


@pytest.mark.parametrize("verdict", ["keep", "pending", "rejected"])
async def test_prepare_preserves_curator_suppression(
    memory_app, memory_client, memory_session_factory, embedding_provider, verdict
):
    """SPEC C.4: one prompt use cannot invalidate a keep or duplicate a repair proposal."""
    await _insert_memory(
        memory_session_factory,
        memory_id=uuid4(),
        label="Release checklist",
        body="Verify the wheel before release.",
        embedding=basis_vector(0),
    )

    class Judge:
        async def verdict(self, finding, report, **kwargs):
            if verdict == "keep":
                return CuratorVerdictDraft(action="keep", rationale="Sufficient detail.")
            return CuratorVerdictDraft(
                action="keyword_repair",
                keywords=["release", "wheel"],
                rationale="Include the wheel.",
            )

    service = CuratorService(
        memory_session_factory,
        HealthReportBuilder(memory_session_factory, duplicate_floor=0.95),
        Judge(),
        memory_app.state.queue_service,
    )
    first = await service.run("owner", machine_id="m8mb")
    assert first.verdict_count == 1
    if verdict == "rejected":
        card = (await memory_app.state.queue_service.list_pending("owner")).cards[0]
        response = await memory_client.post(
            f"/v1/approval-queue/{card.item_uid}/decisions",
            json=dict(
                decision="deny", approval_mode="explicit", actor_class="human", machine_id="m8mb"
            ),
        )
        response.raise_for_status()
    embedding_provider.set("release", basis_vector(0))
    response = await memory_client.post("/v1/inject/prepare", json=_prepare_body(prompt="release"))
    assert len(response.json()["injected"]) == 1
    second = await service.run("owner", machine_id="m8mb")
    assert second.verdict_count == int(verdict != "keep") and second.queued_count == 0


async def test_count_write_requires_existing_head(memory_session_factory):
    """SPEC C.4: the stats writer must report a missing head to its transaction."""
    from spine.db.memory import MemoryUnitNotFoundError, write_injection_stats

    async with memory_session_factory.begin() as session:
        with pytest.raises(MemoryUnitNotFoundError):
            await write_injection_stats(session, uuid4(), {"injections": 1}, datetime.now(UTC))
