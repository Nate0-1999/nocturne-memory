"""Memory's conversation job and its owner-selected extractor policy."""

import hmac
import json
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request

from spine.curation.provider import ExtractorRefused, MemoryModelError
from spine.curation.router import CuratorPolicyWrite
from spine.extraction.contracts import ConversationExtraction, ConversationResult
from spine.extraction.facts import RepairFailed

router = APIRouter(prefix="/v1/conversation-extractions", tags=["conversation extraction"])


@router.get("/configuration")
async def configuration(request: Request, principal_id: str) -> dict[str, str]:
    """A host can resume deferred work when the effective extractor settings change."""
    state = request.app.state
    if state.extractor.provider is None:
        return {"version": "missing-key"}
    settings = state.settings
    policy = await state.extractor_policy.read(principal_id)
    values = [
        policy,
        settings.chat_model,
        settings.chat_base_url,
        settings.openai_api_key.get_secret_value() if settings.openai_api_key else None,
    ]
    version = hmac.digest(
        settings.token.get_secret_value().encode(), json.dumps(values).encode(), "sha256"
    )
    return {"version": version.hex()}


@router.post("", response_model=ConversationResult)
async def extract(body: ConversationExtraction, request: Request):
    version = (await configuration(request, body.principal_id))["version"]
    try:
        return await request.app.state.extractor.run(body)
    except ExtractorRefused as exc:
        raise HTTPException(503, str(exc), headers={"X-Extractor-Configuration": version}) from exc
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
