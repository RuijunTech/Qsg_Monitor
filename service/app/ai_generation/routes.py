"""M7 REST 路由（JWT 保护）。"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from .. import state
from ..auth.deps import get_current_user
from ..auth.schemas import TokenPayload
from .models import EditExpressionRequest, GenerateArtifactRequest
from .validation import ExpressionValidationError

router = APIRouter(prefix="/ai-generation", tags=["ai-generation"])


@router.post("/artifacts/generate")
async def generate(req: GenerateArtifactRequest, actor: TokenPayload = Depends(get_current_user)):
    try:
        return await state.generation_service.generate(req, actor)
    except LookupError:
        raise HTTPException(status_code=404, detail="not found")
    except ExpressionValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        # 上游 Claude 故障不向用户泄露 API key / 原始错误
        raise HTTPException(status_code=502, detail=f"generation failed: {type(e).__name__}")


@router.get("/artifacts")
def list_artifacts(kind: str | None = None, actor: TokenPayload = Depends(get_current_user)):
    return state.artifact_store.list(actor.tenant_id, kind)


@router.get("/artifacts/{artifact_id}")
def get_artifact(artifact_id: UUID, actor: TokenPayload = Depends(get_current_user)):
    a = state.artifact_store.get(actor.tenant_id, artifact_id)
    if a is None:
        raise HTTPException(status_code=404, detail="not found")
    v = state.artifact_store.get_active_version(actor.tenant_id, artifact_id)
    return {"artifact": a, "active_version": v}


@router.get("/artifacts/{artifact_id}/versions")
def list_versions(artifact_id: UUID, actor: TokenPayload = Depends(get_current_user)):
    if state.artifact_store.get(actor.tenant_id, artifact_id) is None:
        raise HTTPException(status_code=404, detail="not found")
    return state.artifact_store.list_versions(actor.tenant_id, artifact_id)


@router.patch("/artifacts/{artifact_id}/expression")
def edit_expression(
    artifact_id: UUID, req: EditExpressionRequest, actor: TokenPayload = Depends(get_current_user)
):
    try:
        return state.generation_service.edit_expression(artifact_id, req, actor)
    except LookupError:
        raise HTTPException(status_code=404, detail="not found")
    except ExpressionValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("/artifacts/{artifact_id}/versions/{version_id}/rollback")
def rollback(
    artifact_id: UUID, version_id: UUID, actor: TokenPayload = Depends(get_current_user)
):
    try:
        return state.generation_service.rollback(artifact_id, version_id, actor)
    except LookupError:
        raise HTTPException(status_code=404, detail="not found")
