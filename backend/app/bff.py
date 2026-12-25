from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from app.auth_routes import router, verify_browser_origin
from app.config import settings
from app.infrastructure.service_proxy import forward
from app.services.browser_auth_session_service import BrowserAuthSessionServiceDep, InvalidBrowserSession


app = FastAPI(title="CommonPlan Web BFF", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    CORSMiddleware, allow_origins=[settings.frontend_url], allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"], allow_headers=["Content-Type", "Accept"],
)
app.include_router(router)


@app.middleware("http")
async def prevent_caching(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
def health():
    return {"status": "ok"}


@app.api_route("/api/v1/{path:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"])
@app.api_route("/users/{path:path}", methods=["GET", "PATCH", "DELETE"])
@app.get("/users")
async def business(request: Request, sessions: BrowserAuthSessionServiceDep, _=Depends(verify_browser_origin)):
    try:
        token = sessions.access_token(request.cookies.get(settings.bff_session_cookie_name))
    except InvalidBrowserSession as exc:
        raise HTTPException(401, "Invalid or expired browser session") from exc
    # Never forward a browser-supplied Authorization, Cookie or service identity.
    return await forward(request, settings.business_api_url, {"Authorization": f"Bearer {token}"})


@app.put("/storage/uploads/{path:path}")
@app.get("/storage/downloads/{path:path}")
async def local_storage(request: Request):
    if settings.object_storage_driver != "local":
        raise HTTPException(404)
    return await forward(request, settings.business_api_url, {})


@app.post("/webhooks/github")
async def github(request: Request):
    headers = {key: request.headers[key] for key in (
        "x-hub-signature-256", "x-github-delivery", "x-github-event", "x-github-hook-id",
    ) if key in request.headers}
    return await forward(request, settings.business_api_url, headers)
