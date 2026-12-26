from secrets import compare_digest

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.auth import AccessTokenCredentials, get_current_user
from app.config import settings
from app.retrieval_routes import router
from app.services.access_token_verifier import (
    AccessTokenVerificationUnavailable, AccessTokenVerifierDep, InvalidAccessToken,
)
from app.services.user_service import UserServiceDep


async def read_identity(request: Request, credentials: AccessTokenCredentials,
                        verifier: AccessTokenVerifierDep, users: UserServiceDep):
    secret = settings.retrieval_service_secret
    supplied = request.headers.get("x-retrieval-service", "")
    if not secret or not compare_digest(secret.encode(), supplied.encode()):
        raise HTTPException(403, "Internal service required")
    if not credentials:
        raise HTTPException(401, "Authentication required")
    try:
        principal = await run_in_threadpool(verifier.verify, credentials.credentials)
    except InvalidAccessToken as exc:
        raise HTTPException(401, "Invalid access token") from exc
    except AccessTokenVerificationUnavailable as exc:
        raise HTTPException(503, "Authentication service unavailable") from exc
    # Only Business API provisions profiles. Retrieval re-checks user and scope.
    user = await run_in_threadpool(users.get_by_identity, principal.issuer, principal.subject)
    if not user or user.is_deleted:
        raise HTTPException(403, "No active profile")
    return user


app = FastAPI(title="CommonPlan AI/RAG", docs_url=None, redoc_url=None, openapi_url=None)
app.dependency_overrides[get_current_user] = read_identity
app.include_router(router)


@app.get("/health")
def health():
    return {"status": "ok"}
