"""Memory's conversation job and its owner-selected extractor policy."""

from datetime import datetime

from fastapi import APIRouter, HTTPException, Request

from spine.curation.provider import MemoryModelError
from spine.curation.router import CuratorPolicyWrite
from spine.extraction.contracts import ConversationExtraction, ConversationResult
from spine.extraction.facts import RepairFailed

router = APIRouter(prefix="/v1/conversation-extractions", tags=["conversation extraction"])


@router.post("", response_model=ConversationResult)
async def extract(body: ConversationExtraction, request: Request):
    try:
        return await request.app.state.extractor.run(body)
    except (MemoryModelError, RepairFailed) as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/idle-cutoff")
async def idle_cutoff(request: Request) -> dict[str, datetime | None]:
    return {"cutoff": request.app.state.extractor.idle_cutoff()}


def owner_policy(request, principal):
    if request.app.state.settings.owner_principal_id != principal:
        raise HTTPException(403, "Only the Palace owner can configure extractor models.")
    return request.app.state.extractor_policy


@router.get("/model-policy")
async def policy(request: Request, principal_id: str) -> dict[str, str]:
    return {"policy": await owner_policy(request, principal_id).read(principal_id)}


@router.put("/model-policy")
async def set_policy(request: Request, body: CuratorPolicyWrite) -> dict[str, str]:
    try:
        return {
            "policy": await owner_policy(request, body.principal_id).save(
                body.principal_id, body.policy
            )
        }
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
