"""FL-172 archive round trips on real PostgreSQL."""

import json
from uuid import uuid4

import pytest
from conftest import basis_vector

from spine.ids import mint_ulid


async def test_archive_retains_lineage_and_refuses_partial_conflicting_import(
    memory_client,
    embedding_provider,
):
    """A-071 preserves inactive source heads, child edges and revisions atomically."""
    source = "Alpha and beta are separate facts."
    embedding_provider.set(source, basis_vector(0))
    embedding_provider.set("Alpha is first.", basis_vector(1))
    embedding_provider.set("Beta is second.", basis_vector(2))
    response = await memory_client.post(
        "/v1/memory-splits",
        json={
            "principal_id": "source",
            "source_body": source,
            "editor": "user",
            "machine_id": "fixture",
            "children": [
                {"label": "Alpha", "body": "Alpha is first.", "keywords": ["alpha", "first"]},
                {"label": "Beta", "body": "Beta is second.", "keywords": ["beta", "second"]},
            ],
        },
    )
    assert response.status_code == 201, response.text
    archive = (
        await memory_client.get("/v1/memories/export", params={"principal_id": "source"})
    ).json()
    assert archive["format"] == "nocturne-memories-v1"
    assert len(archive["memories"]) == 3
    assert len(archive["edges"]) == 2
    assert archive["revisions"]
    empty = await memory_client.get("/v1/memories/export", params={"principal_id": "stranger"})
    assert empty.json()["memories"] == []
    # Disjoint IDs represent another Palace without replacing the test database.
    encoded = json.dumps(archive)
    for row in archive["memories"]:
        encoded = encoded.replace(row["id"], str(uuid4()))
    for row in archive["revisions"]:
        encoded = encoded.replace(row["rev_uid"], mint_ulid())
    for row in archive["edges"]:
        encoded = encoded.replace(row["edge_uid"], mint_ulid())
    copied = json.loads(encoded)
    copied["format"] = "osimos-memories-v1"
    copied["principal_id"] = "destination"
    for row in (*copied["memories"], *copied["queue"]):
        row["principal_id"] = "destination"
    response = await memory_client.post(
        "/v1/memories/import", params={"principal_id": "destination"}, json=copied
    )
    assert response.status_code == 200, response.text
    restored = (
        await memory_client.get("/v1/memories/export", params={"principal_id": "destination"})
    ).json()
    for key in ("memories", "revisions", "edges", "queue", "decisions"):
        assert sorted(restored[key], key=str) == sorted(copied[key], key=str)
    assert restored["format"] == "nocturne-memories-v1"
    for principal in ("destination", "stranger"):
        response = await memory_client.post(
            "/v1/memories/import", params={"principal_id": principal}, json=copied
        )
        assert response.status_code == 409
    after = await memory_client.get("/v1/memories/export", params={"principal_id": "destination"})
    assert after.json() == restored


async def test_an_archive_from_before_the_folder_list_still_imports(
    memory_client,
    embedding_provider,
):
    """A-071 / F146: memories exported before migration 0026 carry no origin_locations and
    import with an empty folder list instead of a conflict."""
    source = "Gamma is third and delta is fourth."
    embedding_provider.set(source, basis_vector(3))
    embedding_provider.set("Gamma is third.", basis_vector(4))
    embedding_provider.set("Delta is fourth.", basis_vector(5))
    created = await memory_client.post(
        "/v1/memory-splits",
        json={
            "principal_id": "older",
            "source_body": source,
            "editor": "user",
            "machine_id": "fixture",
            "children": [
                {"label": "Gamma", "body": "Gamma is third.", "keywords": ["gamma", "third"]},
                {"label": "Delta", "body": "Delta is fourth.", "keywords": ["delta", "fourth"]},
            ],
        },
    )
    assert created.status_code == 201, created.text
    archive = (
        await memory_client.get("/v1/memories/export", params={"principal_id": "older"})
    ).json()
    encoded = json.dumps(archive)
    for row in archive["memories"]:
        encoded = encoded.replace(row["id"], str(uuid4()))
    for row in archive["revisions"]:
        encoded = encoded.replace(row["rev_uid"], mint_ulid())
    for row in archive["edges"]:
        encoded = encoded.replace(row["edge_uid"], mint_ulid())
    older = json.loads(encoded.replace('"principal_id": "older"', '"principal_id": "restored"'))
    older["principal_id"] = "restored"
    for row in older["memories"]:
        del row["origin_locations"]
    response = await memory_client.post(
        "/v1/memories/import", params={"principal_id": "restored"}, json=older
    )
    assert response.status_code == 200, response.text
    restored = (
        await memory_client.get("/v1/memories/export", params={"principal_id": "restored"})
    ).json()
    assert [row["origin_locations"] for row in restored["memories"]] == [[], [], []]


@pytest.mark.parametrize("damage", [None, "finding", "verdict"])
async def test_curator_feedback_survives_export_to_a_fresh_palace(
    migrated_database_url,
    memory_client,
    memory_app,
    embedding_provider,
    memory_session_factory,
    damage,
):
    """A-071 / SD-074: moving a memory must preserve its actionable curator proposal."""
    import asyncio

    import asyncpg
    from conftest import TOKEN
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from test_curation import _install_fixture_curator, _seed_mess

    from spine.config import Settings
    from spine.db.migrate import upgrade_head
    from spine.main import create_app

    owner = {"principal_id": "fixture-owner"}
    await _seed_mess(memory_client, embedding_provider, memory_session_factory)
    curator = _install_fixture_curator(memory_app, memory_session_factory)
    await curator.run("fixture-owner", machine_id="fixture", trigger="manual")
    cards = (await memory_client.get("/v1/approval-queue", params=owner)).json()["cards"]
    card = next(card for card in cards if card["verdict"] == "merge")
    feedback = f"/v1/approval-queue/{card['item_uid']}/feedback"
    note = {"feedback": "Keep the closing hour.", "actor_class": "human", "machine_id": "fixture"}
    prior = await memory_client.post(feedback, json=note)
    assert prior.status_code == 200, prior.text
    sibling = next(other for other in cards if other["item_uid"] != card["item_uid"])
    decision = {
        "decision": "deny",
        "approval_mode": "explicit",
        "actor_class": "human",
        "machine_id": "fixture",
    }
    if damage:
        decided = await memory_client.post(
            f"/v1/approval-queue/{sibling['item_uid']}/decisions", json=decision
        )
        assert decided.status_code == 200, decided.text
        async with memory_session_factory() as session, session.begin():
            params = {"missing": mint_ulid(), "item": sibling["item_uid"]}
            if damage == "verdict":
                await session.execute(
                    text("""
                    INSERT INTO curator_finding
                        (finding_uid, run_uid, ordinal, kind, memory_ids, evidence, fingerprint)
                    SELECT :missing, f.run_uid, 100, f.kind, f.memory_ids, f.evidence, f.fingerprint
                    FROM curator_finding f JOIN approval_queue_item q
                        ON q.curator_finding_uid=f.finding_uid
                    WHERE q.item_uid=:item
                """),
                    params,
                )
            await session.execute(
                text(
                    "UPDATE approval_queue_item SET curator_finding_uid=:missing "
                    "WHERE item_uid=:item"
                ),
                params,
            )
    exported = await memory_client.get("/v1/memories/export", params=owner)
    archive = exported.json()

    db = await asyncpg.connect(migrated_database_url.replace("+asyncpg", ""))
    name = f"archive_{uuid4().hex}"
    url = migrated_database_url.rsplit("/", 1)[0] + "/" + name
    engine = create_async_engine(url)
    try:
        await db.execute(f'CREATE DATABASE "{name}"')
        await asyncio.to_thread(upgrade_head, url)
        app = create_app(
            Settings(database_url=url, token=TOKEN),
            session_factory=async_sessionmaker(engine),
            embedding_provider=embedding_provider,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as destination:
            incomplete = {**archive, "curator_verdicts": []}
            refused = await destination.post("/v1/memories/import", params=owner, json=incomplete)
            assert refused.status_code == 409
            imported = await destination.post("/v1/memories/import", params=owner, json=archive)
            assert imported.status_code == 200, imported.text
            if damage:
                assert exported.headers["X-Osimos-Omitted-Curator-Cards"] == "1"
                assert exported.headers["X-Nocturne-Omitted-Curator-Cards"] == "1"
                assert sibling["item_uid"] not in {
                    row["item_uid"] for row in archive["queue"] + archive["decisions"]
                }
            cards = (await destination.get("/v1/approval-queue", params=owner)).json()["cards"]
            assert card["item_uid"] in {row["item_uid"] for row in cards}
            response = await destination.post(feedback, json=note)
            assert response.status_code == 200, response.text
            restored = (await destination.get("/v1/memories/export", params=owner)).json()
            ids = {row["action_uid"] for row in restored["curator_actions"]}
            assert {prior.json()["feedback_uid"], response.json()["feedback_uid"]} <= ids
            decided = await destination.post(
                f"/v1/approval-queue/{card['item_uid']}/decisions", json=decision
            )
            assert decided.status_code == 200, decided.text
    finally:
        await engine.dispose()
        await db.execute(f'DROP DATABASE IF EXISTS "{name}"')
        await db.close()
