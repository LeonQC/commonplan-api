from fastapi import APIRouter, HTTPException, Request

from app.auth import CurrentUser
from app.config import settings
from app.infrastructure.service_proxy import forward


router = APIRouter(prefix="/api/v1", tags=["retrieval"])


@router.post("/workspaces/{workspace_id}/retrieval/{operation}")
async def retrieval(request: Request, workspace_id: str, operation: str, user: CurrentUser):
    if operation not in {"search", "hybrid-search", "answer"}:
        raise HTTPException(404)
    if not settings.retrieval_enabled or not settings.retrieval_service_secret:
        raise HTTPException(503, "Retrieval service is not configured")
    return await forward(request, settings.retrieval_service_url, {
        "Authorization": request.headers["authorization"],
        "X-Retrieval-Service": settings.retrieval_service_secret,
    })
