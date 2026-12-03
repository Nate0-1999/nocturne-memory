"""Principal-scoped memory archives with intact revision and relationship lineage."""

import json
from typing import Any, Literal

from fastapi import APIRouter, Request, Response
from pydantic import Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spine.contracts import ContractModel
from spine.db.models import (
    ApprovalDecision,
    ApprovalQueueItem,
    CuratorAction,
    CuratorFinding,
    CuratorRun,
    CuratorVerdict,
    MemoryEdge,
    MemoryRevision,
    MemoryUnit,
)
from spine.problems import ProblemJSONResponse, problem_response

router = APIRouter(tags=["portability"])
_TABLES = (
    MemoryUnit,
    MemoryRevision,
    MemoryEdge,
    ApprovalQueueItem,
    ApprovalDecision,
    CuratorRun,
    CuratorFinding,
    CuratorVerdict,
    CuratorAction,
)
_CARD_FINDINGS = """
    SELECT f.finding_uid FROM approval_queue_item q
    JOIN curator_finding f ON f.finding_uid=q.curator_finding_uid
    JOIN curator_run r ON r.run_uid=f.run_uid AND r.run_uid=q.curator_run_uid
    JOIN curator_verdict v ON v.finding_uid=f.finding_uid
    WHERE q.principal_id=:principal AND r.principal_id=:principal
"""
_SCOPES = (
    "t.principal_id = :principal",
    "t.memory_id IN (SELECT id FROM memory_unit WHERE principal_id = :principal)",
    "t.from_memory_id IN (SELECT id FROM memory_unit WHERE principal_id = :principal) "
    "AND t.to_memory_id IN (SELECT id FROM memory_unit WHERE principal_id = :principal)",
    "t.principal_id = :principal",
    "t.item_uid IN (SELECT item_uid FROM approval_queue_item WHERE principal_id = :principal)",
    f"t.principal_id=:principal AND t.run_uid IN "
    f"(SELECT run_uid FROM curator_finding WHERE finding_uid IN ({_CARD_FINDINGS}))",
    f"t.finding_uid IN ({_CARD_FINDINGS})",
    f"t.finding_uid IN ({_CARD_FINDINGS})",
    f"t.finding_uid IN ({_CARD_FINDINGS})",
)


class MemoryArchive(ContractModel):
    format: Literal["nocturne-memories-v1"] = "nocturne-memories-v1"
    principal_id: str = Field(min_length=1)
    memories: list[dict[str, Any]]
    revisions: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    queue: list[dict[str, Any]]
    decisions: list[dict[str, Any]]
    curator_runs: list[dict[str, Any]] = Field(default_factory=list)
    curator_findings: list[dict[str, Any]] = Field(default_factory=list)
    curator_verdicts: list[dict[str, Any]] = Field(default_factory=list)
    curator_actions: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("format", mode="before")
    @classmethod
    def read_format(cls, value: Any) -> Any:
        return "nocturne-memories-v1" if value == "osimos-memories-v1" else value


class PortabilityService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def export(self, principal_id: str) -> tuple[MemoryArchive, int]:
        async with self._sessions() as session, session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            groups = []
            for model, scope in zip(_TABLES, _SCOPES, strict=True):
                # Identifiers and predicates are fixed here, never supplied by the archive.
                rows = await session.scalars(
                    text(f"SELECT row_to_json(t) FROM {model.__tablename__} t WHERE {scope}"),
                    {"principal": principal_id},
                )
                groups.append(list(rows))
        archive = MemoryArchive(
            principal_id=principal_id,
            **dict(
                zip(
                    (
                        "memories",
                        "revisions",
                        "edges",
                        "queue",
                        "decisions",
                        "curator_runs",
                        "curator_findings",
                        "curator_verdicts",
                        "curator_actions",
                    ),
                    groups,
                    strict=True,
                )
            ),
        )
        findings = {row["finding_uid"] for row in archive.curator_findings}
        omitted = {
            row["item_uid"]
            for row in archive.queue
            if row["birthplace"] == "curator" and row["curator_finding_uid"] not in findings
        }
        if omitted:
            archive.queue = [row for row in archive.queue if row["item_uid"] not in omitted]
            archive.decisions = [row for row in archive.decisions if row["item_uid"] not in omitted]
            archive.curator_actions = [
                row for row in archive.curator_actions if row["queue_item_uid"] not in omitted
            ]
        return archive, len(omitted)

    @staticmethod
    def validate_archive(principal_id: str, archive: MemoryArchive) -> None:
        if principal_id != archive.principal_id:
            raise ValueError("The archive belongs to a different principal.")
        memory_ids = {row.get("id") for row in archive.memories}
        revision_ids = {row.get("rev_uid") for row in archive.revisions}
        queue_ids = {row.get("item_uid") for row in archive.queue}
        if any(
            row.get("principal_id") != principal_id for row in (*archive.memories, *archive.queue)
        ):
            raise ValueError("The archive contains a different principal.")
        if any(
            row.get("memory_id") not in memory_ids
            or (row.get("parent_uid") is not None and row["parent_uid"] not in revision_ids)
            for row in archive.revisions
        ):
            raise ValueError("The archive has incomplete revision lineage.")
        if any(
            row.get("from_memory_id") not in memory_ids or row.get("to_memory_id") not in memory_ids
            for row in archive.edges
        ):
            raise ValueError("The archive has incomplete memory relationships.")
        if any(row.get("candidate_memory_id") not in memory_ids for row in archive.queue) or any(
            row.get("item_uid") not in queue_ids for row in archive.decisions
        ):
            raise ValueError("The archive has incomplete review lineage.")
        card_findings = {
            r["curator_finding_uid"] for r in archive.queue if r.get("curator_finding_uid")
        }
        findings = {r.get("finding_uid"): r.get("run_uid") for r in archive.curator_findings}
        verdicts = {r.get("verdict_uid"): r.get("finding_uid") for r in archive.curator_verdicts}
        runs = {r.get("run_uid") for r in archive.curator_runs}
        if (
            card_findings != findings.keys()
            or card_findings != set(verdicts.values())
            or set(findings.values()) != runs
            or any(r.get("principal_id") != principal_id for r in archive.curator_runs)
            or any(
                verdicts.get(r.get("verdict_uid")) != r.get("finding_uid")
                or (r.get("queue_item_uid") is not None and r["queue_item_uid"] not in queue_ids)
                for r in archive.curator_actions
            )
        ):
            raise ValueError("The archive has incomplete curator review lineage.")

    async def import_archive(self, principal_id: str, archive: MemoryArchive) -> dict[str, int]:
        self.validate_archive(principal_id, archive)
        for row in archive.memories:
            # F146: an archive exported before migration 0026 has no folder list.
            row.setdefault("origin_locations", [])
        groups = (
            archive.memories,
            archive.revisions,
            archive.edges,
            archive.queue,
            archive.decisions,
            archive.curator_runs,
            archive.curator_findings,
            archive.curator_verdicts,
            archive.curator_actions,
        )
        async with self._sessions() as session, session.begin():
            for model, rows in zip(_TABLES, groups, strict=True):
                columns = ", ".join(
                    column.name for column in model.__table__.columns if column.name != "search_tsv"
                )
                await session.execute(
                    text(
                        f"INSERT INTO {model.__tablename__} ({columns}) "
                        f"SELECT {columns} FROM json_populate_recordset("
                        f"NULL::{model.__tablename__}, "
                        "CAST(:rows AS json))"
                    ),
                    {"rows": json.dumps(rows)},
                )
        return {
            "memories": len(archive.memories),
            "revisions": len(archive.revisions),
            "edges": len(archive.edges),
        }


@router.get("/v1/memories/export", response_model=MemoryArchive)
async def export_memories(principal_id: str, request: Request, response: Response) -> MemoryArchive:
    archive, omitted = await request.app.state.portability_service.export(principal_id)
    response.headers["X-Osimos-Omitted-Curator-Cards"] = str(omitted)
    response.headers["X-Nocturne-Omitted-Curator-Cards"] = str(omitted)
    return archive


@router.post("/v1/memories/import", response_model=dict[str, int])
async def import_memories(
    principal_id: str,
    archive: MemoryArchive,
    request: Request,
) -> dict[str, int] | ProblemJSONResponse:
    try:
        return await request.app.state.portability_service.import_archive(principal_id, archive)
    except (ValueError, IntegrityError, DataError):
        return problem_response(
            status=409,
            title="Archive conflict",
            detail=(
                "The archive has conflicting IDs, incomplete lineage, or a different principal. "
                "Nothing was imported. Use a fresh Palace with the archive's principal."
            ),
            instance=request.url.path,
            endpoint="POST /v1/memories/import",
        )
