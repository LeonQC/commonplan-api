import asyncio
import json
import logging
from threading import Event

from fastapi import APIRouter, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from app.auth import CurrentUser
from app.infrastructure.retrieval_session import open_retrieval_session
from app.retrieval_schemas import (
    GroundedAnswerRequest,
    GroundedAnswerResponse,
    HybridRetrievalSearchRequest,
    HybridRetrievalSearchResponse,
    RetrievalSearchRequest,
    RetrievalSearchResponse,
)
from app.services.retrieval_service import (
    RetrievalForbidden,
    RetrievalNotFound,
    RetrievalServiceDep,
    RetrievalUnavailable,
)


router = APIRouter(prefix="/api/v1", tags=["retrieval"])
logger = logging.getLogger(__name__)
STREAM_TYPE = "application/x-ndjson"


class StreamClosed(Exception):
    pass


def stream_answer(user_id, workspace_id, payload):
    async def events():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        closed = Event()

        def emit(event):
            if closed.is_set():
                raise StreamClosed
            loop.call_soon_threadsafe(queue.put_nowait, event)

        def run():
            try:
                with open_retrieval_session(user_id) as (user, service):
                    result = service.answer(
                        user, workspace_id, **payload.model_dump(),
                        on_progress=lambda node, state, steps: emit({
                            "type": "progress", "node": node, "state": state, "steps": steps,
                        }),
                    )
                    data = GroundedAnswerResponse.model_validate(result).model_dump(mode="json")
                emit({"type": "result", "data": data})
            except StreamClosed:
                return
            except Exception as exc:
                detail = {
                    RetrievalForbidden: "Insufficient retrieval access",
                    RetrievalNotFound: "Retrieval scope not found",
                    RetrievalUnavailable: "Grounded answer generation is unavailable",
                }.get(type(exc), "Answer request failed")
                if detail == "Answer request failed":
                    logger.exception("Answer stream failed")
                if not closed.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, {"type": "error", "detail": detail})

        worker = asyncio.create_task(run_in_threadpool(run))
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), 10)
                except TimeoutError:
                    event = {"type": "heartbeat"}
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["type"] in {"result", "error"}:
                    break
        finally:
            closed.set()
            worker.cancel()

    return StreamingResponse(
        events(), media_type=STREAM_TYPE,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "Vary": "Accept"},
    )


@router.post(
    "/workspaces/{workspace_id}/retrieval/search",
    response_model=RetrievalSearchResponse,
)
def search_knowledge(
    workspace_id: str,
    payload: RetrievalSearchRequest,
    current_user: CurrentUser,
    service: RetrievalServiceDep,
):
    try:
        return service.search(
            current_user,
            workspace_id,
            query=payload.query,
            mode=payload.mode,
            team_ids=payload.team_ids,
            project_id=payload.project_id,
            issue_id=payload.issue_id,
            limit=payload.limit,
        )
    except RetrievalNotFound as exc:
        raise HTTPException(status_code=404, detail="Retrieval scope not found") from exc
    except RetrievalForbidden as exc:
        raise HTTPException(status_code=403, detail="Insufficient retrieval access") from exc
    except RetrievalUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Retrieval model is unavailable",
        ) from exc


@router.post(
    "/workspaces/{workspace_id}/retrieval/hybrid-search",
    response_model=HybridRetrievalSearchResponse,
)
def hybrid_search_knowledge(
    workspace_id: str,
    payload: HybridRetrievalSearchRequest,
    current_user: CurrentUser,
    service: RetrievalServiceDep,
):
    try:
        return service.hybrid_search(
            current_user,
            workspace_id,
            **payload.model_dump(),
        )
    except RetrievalNotFound as exc:
        raise HTTPException(status_code=404, detail="Retrieval scope not found") from exc
    except RetrievalForbidden as exc:
        raise HTTPException(status_code=403, detail="Insufficient retrieval access") from exc
    except RetrievalUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Retrieval model is unavailable",
        ) from exc


@router.post(
    "/workspaces/{workspace_id}/retrieval/answer",
    response_model=GroundedAnswerResponse,
)
def answer_from_knowledge(
    workspace_id: str,
    payload: GroundedAnswerRequest,
    request: Request,
    current_user: CurrentUser,
    service: RetrievalServiceDep,
):
    if STREAM_TYPE in request.headers.get("accept", ""):
        return stream_answer(current_user.id, workspace_id, payload)
    try:
        return service.answer(
            current_user,
            workspace_id,
            **payload.model_dump(),
        )
    except RetrievalNotFound as exc:
        raise HTTPException(status_code=404, detail="Retrieval scope not found") from exc
    except RetrievalForbidden as exc:
        raise HTTPException(status_code=403, detail="Insufficient retrieval access") from exc
    except RetrievalUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Grounded answer generation is unavailable",
        ) from exc
