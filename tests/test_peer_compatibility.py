"""Persisted protocol values shared with the published Palace."""

from hashlib import sha256
from uuid import uuid4

import pytest
from conftest import basis_vector
from sqlalchemy import text

from spine.curation.contracts import PalaceHealthReport


@pytest.mark.parametrize("name", ["osimos.palace-health", "nocturne.palace-health"])
def test_health_format_is_readable_after_rollback(name):
    """SPEC D.2 052: a report read from either generation must serialize for the previous reader."""
    report = PalaceHealthReport(
        format=name,
        principal_id="owner",
        as_of="2026-12-03T00:00:00Z",
        corpus_revision="r",
        active_units=0,
        clusters=[],
        findings=[],
        keyword_coverage_percent="0",
        stats_delta={},
    )
    assert report.model_dump(mode="json")["format"] == "nocturne.palace-health"


async def test_published_seed_replay_finds_queue_without_a_source_binding(
    memory_client, embedding_provider, memory_session_factory
):
    """A-033: the persisted queue identity is sufficient when a seed's source binding is absent."""
    markdown = "# Rules\n"
    published_uid = "481efb20-72bd-8e9f-87bd-23df46904c3f"
    embedding_provider.set(markdown, basis_vector(0))
    embedding_provider.set("Keep one card.", basis_vector(1))
    body = dict(
        principal_id="owner",
        batch_uid=str(uuid4()),
        source_name="notes.md",
        source_sha256=sha256(markdown.encode()).hexdigest(),
        markdown=markdown,
        machine_id="fixture",
        editor="seed-splitter",
        candidates=[
            dict(
                label="Rules",
                body="Keep one card.",
                kind="fact",
                keywords=["seed", "rules"],
                verdict="new",
            )
        ],
    )
    created = await memory_client.post("/v1/seeds", json=body)
    assert created.status_code == 200
    card = created.json()["cards"][0]["item_uid"]
    async with memory_session_factory.begin() as session:
        await session.execute(
            text("UPDATE approval_queue_item SET batch_uid=:uid WHERE item_uid=:card"),
            {"uid": published_uid, "card": card},
        )
    replay = await memory_client.post("/v1/seeds", json={**body, "batch_uid": published_uid})
    assert replay.status_code == 200
    assert replay.json()["batch_uid"] == published_uid
    assert [row["item_uid"] for row in replay.json()["cards"]] == [card]
