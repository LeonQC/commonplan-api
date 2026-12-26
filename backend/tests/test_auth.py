import base64
import uuid
from datetime import datetime, timedelta, timezone

import fakeredis
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.infrastructure.redis import get_redis_client
from app.main import app
from app.bff import app as bff
from app.browser_session import BrowserAuthSession
from app.browser_schemas import IdentityUserRead, InternalAuthTokenResponse
from app.services.auth_service_client import get_auth_service_client
from app.services.access_token_verifier import (
    AccessTokenVerifier,
    AuthPrincipal,
    InvalidAccessToken,
    get_access_token_verifier,
)
from app.services.user_service import get_user_service


engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def override_get_db():
    with TestingSession() as db:
        yield db


class FakeVerifier:
    def verify(self, token: str) -> AuthPrincipal:
        if token != "valid-token":
            raise InvalidAccessToken
        return AuthPrincipal(
            issuer=settings.auth_issuer,
            subject="4d067f9e-e915-43e2-bd2a-1f03da788bbb",
            email="ada@example.com",
            name="Ada Lovelace",
            avatar_url=None,
        )


app.dependency_overrides[get_db] = override_get_db
app.dependency_overrides[get_access_token_verifier] = lambda: FakeVerifier()
app.dependency_overrides[get_redis_client] = lambda: fakeredis.aioredis.FakeRedis(
    decode_responses=True
)
client = TestClient(app)


class FakeAuthClient:
    refresh_values: list[str] = []

    def _token(self, suffix: str) -> InternalAuthTokenResponse:
        now = datetime.now(timezone.utc)
        return InternalAuthTokenResponse(
            access_token=f"access-{suffix}",
            refresh_token=f"refresh-{suffix}",
            expires_in=900,
            user=IdentityUserRead(
                id="4d067f9e-e915-43e2-bd2a-1f03da788bbb",
                email="ada@example.com",
                name="Ada Lovelace",
                avatar_url=None,
                is_active=True,
                created_at=now,
                updated_at=now,
            ),
        )

    async def register(self, _payload):
        return self._token("register")

    async def login(self, _payload):
        return self._token("login")

    async def refresh(self, refresh_token):
        self.refresh_values.append(refresh_token)
        return self._token("rotated")

    async def logout(self, refresh_token):
        self.refresh_values.append(refresh_token)

    async def exchange(self, _code):
        return self._token("google")

    async def google_status(self):
        return {"configured": True}


fake_auth_client = FakeAuthClient()
bff.dependency_overrides[get_auth_service_client] = lambda: fake_auth_client
bff.dependency_overrides[get_db] = override_get_db
browser = TestClient(bff, headers={"Origin": settings.frontend_url})


@pytest.fixture(autouse=True)
def reset_database():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    client.cookies.clear()
    browser.cookies.clear()
    fake_auth_client.refresh_values.clear()
    yield


def bearer(token: str = "valid-token") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_health_and_bff_auth_are_public_but_business_api_is_not():
    assert client.get("/health").status_code == 200
    assert client.get("/auth/google/status").status_code == 404
    assert browser.get("/auth/google/status").status_code == 200
    google_login = browser.get("/auth/google/login", follow_redirects=False)
    assert google_login.status_code == 307
    assert google_login.headers["location"].endswith("/auth/google/login")
    assert browser.post("/auth/login", json={}).status_code == 422


def test_browser_receives_only_opaque_session_and_tokens_stay_encrypted_server_side():
    response = browser.post(
        "/auth/login",
        json={"email": "ada@example.com", "password": "password"},
    )
    assert response.status_code == 200
    assert "access_token" not in response.json()
    assert "refresh_token" not in response.json()
    browser_session = browser.cookies.get(settings.bff_session_cookie_name)
    assert browser_session and browser_session != "refresh-login"

    with TestingSession() as db:
        stored = db.scalar(select(BrowserAuthSession))
        assert stored is not None
        assert stored.encrypted_refresh_token != "refresh-login"
        assert "refresh-login" not in stored.encrypted_refresh_token
        assert "access-login" not in stored.encrypted_access_token


def test_bff_uses_and_rotates_server_side_refresh_token():
    browser.post(
        "/auth/login",
        json={"email": "ada@example.com", "password": "password"},
    )
    old_session = browser.cookies.get(settings.bff_session_cookie_name)
    response = browser.post("/auth/refresh")
    new_session = browser.cookies.get(settings.bff_session_cookie_name)

    assert response.status_code == 200
    assert "access_token" not in response.json()
    assert "refresh_token" not in response.json()
    assert fake_auth_client.refresh_values == ["refresh-login"]
    assert new_session != old_session


@pytest.fixture
def session_clock(monkeypatch):
    from app.services import browser_auth_session_service as sessions

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    current = start

    def advance(days, seconds=0):
        nonlocal current
        current = start + timedelta(days=days, seconds=seconds)

    monkeypatch.setattr(sessions, "_now", lambda: current)
    monkeypatch.setattr(settings, "bff_session_idle_seconds", 7 * 86400)
    monkeypatch.setattr(settings, "bff_session_absolute_seconds", 30 * 86400)
    monkeypatch.setattr(settings, "refresh_token_max_age_seconds", 30 * 86400)
    response = browser.post("/auth/login", json={"email": "ada@example.com", "password": "password"})
    assert response.status_code == 200
    assert "Max-Age=2592000" in response.headers["set-cookie"]
    return advance


@pytest.mark.parametrize("path", ["/users/me", "/auth/refresh"])
def test_idle_deadline_rejects_access_and_refresh(path, session_clock):
    session_clock(7)
    response = browser.request("POST" if path.startswith("/auth") else "GET", path)
    assert response.status_code == 401
    assert not fake_auth_client.refresh_values
    with TestingSession() as db:
        assert db.scalar(select(BrowserAuthSession)).revoked_at is not None


def test_activity_extends_only_idle_window(monkeypatch, session_clock):
    from app import bff as gateway
    from fastapi import Response

    async def forward(*args):
        return Response(status_code=204)

    monkeypatch.setattr(gateway, "forward", forward)
    session_clock(7, -1)
    assert browser.get("/users/me").status_code == 204
    session_clock(13)
    assert browser.post("/auth/refresh").status_code == 200
    session_clock(20)
    assert browser.get("/users/me").status_code == 401


@pytest.mark.parametrize("path", ["/users/me", "/auth/refresh"])
def test_rotation_never_extends_absolute_deadline(path, session_clock):
    for day in (6, 12, 18, 24, 29):
        session_clock(day)
        response = browser.post("/auth/refresh")
        assert response.status_code == 200
        assert f"Max-Age={(30 - day) * 86400}" in response.headers["set-cookie"]
    session_clock(30)
    assert browser.request("POST" if path.startswith("/auth") else "GET", path).status_code == 401
    assert len(fake_auth_client.refresh_values) == 5


def test_legacy_rolling_expiry_cannot_override_original_login(session_clock):
    with TestingSession() as db:
        record = db.scalar(select(BrowserAuthSession))
        record.updated_at = record.created_at + timedelta(days=29)
        record.expires_at = record.created_at + timedelta(days=59)
        db.commit()
    session_clock(30)
    assert browser.post("/auth/refresh").status_code == 401
    assert not fake_auth_client.refresh_values


def test_refresh_crossing_absolute_deadline_does_not_issue_cookie(monkeypatch, session_clock):
    for day in (6, 12, 18, 24, 29):
        session_clock(day)
        assert browser.post("/auth/refresh").status_code == 200
    session_clock(30, -1)
    refresh = fake_auth_client.refresh

    async def delayed_refresh(token):
        session_clock(30)
        return await refresh(token)

    monkeypatch.setattr(fake_auth_client, "refresh", delayed_refresh)
    assert browser.post("/auth/refresh").status_code == 401
    assert browser.cookies.get(settings.bff_session_cookie_name) is None


def test_bff_rejects_cross_site_auth_requests_and_clears_invalid_session():
    rejected = browser.post(
        "/auth/login",
        headers={"Origin": "https://attacker.example"},
        json={"email": "ada@example.com", "password": "password"},
    )
    assert rejected.status_code == 403

    browser.cookies.set(
        settings.bff_session_cookie_name,
        "invalid-session",
        domain="testserver.local",
        path="/auth",
    )
    invalid = browser.post("/auth/refresh")
    assert invalid.status_code == 401
    assert browser.cookies.get(settings.bff_session_cookie_name) is None


def test_bff_rejects_spoofed_credentials_and_only_forwards_vault_token(monkeypatch):
    from app import bff as gateway
    from fastapi import Response

    async def forward(request, base_url, headers):
        assert headers == {"Authorization": "Bearer access-login"}
        return Response(status_code=204)

    monkeypatch.setattr(gateway, "forward", forward)
    spoof = {"Authorization": "Bearer forged", "X-Retrieval-Service": "forged"}
    assert browser.get("/users/me", headers=spoof).status_code == 401
    browser.post("/auth/login", json={"email": "ada@example.com", "password": "password"})
    assert browser.get("/users/me", headers=spoof).status_code == 204
    assert browser.post("/api/v1/workspaces", headers={"Origin": "https://bad.example"}).status_code == 403
    assert browser.get("/internal/auth/login").status_code == 404
    assert browser.post("/auth/logout").status_code == 204
    assert browser.get("/users/me").status_code == 401


def test_ai_rag_requires_service_and_user_identity(monkeypatch):
    from app.ai_rag import app as rag
    monkeypatch.setattr(settings, "retrieval_service_secret", "test-only")
    rag.dependency_overrides[get_db] = override_get_db
    rag.dependency_overrides[get_access_token_verifier] = lambda: FakeVerifier()
    path = "/api/v1/workspaces/unknown/retrieval/search"
    with TestClient(rag) as ai:
        assert ai.post(path, headers=bearer(), json={"query": "test"}).status_code == 403
        service = {"X-Retrieval-Service": "test-only"}
        assert ai.post(path, headers=service, json={"query": "test"}).status_code == 401
        assert ai.post(path, headers={**service, **bearer()}, json={"query": "test"}).status_code == 403
        assert ai.get("/users/me").status_code == 404
    rag.dependency_overrides.pop(get_db)
    rag.dependency_overrides.pop(get_access_token_verifier)


@pytest.mark.parametrize(
    ("method", "path", "json_body"),
    [
        ("get", "/users/me", None),
        ("get", "/users", None),
        ("get", "/users/1", None),
        ("patch", "/users/1", {"name": "Updated User"}),
        ("delete", "/users/1", None),
        ("get", "/api/v1/workspaces", None),
        ("post", "/api/v1/workspaces", {"name": "Acme", "slug": "acme"}),
        ("get", "/api/v1/workspaces/workspace-1/teams", None),
        ("post", "/api/v1/workspaces/workspace-1/teams", {"name": "Core", "issue_prefix": "CORE"}),
        ("get", "/api/v1/workspaces/workspace-1/teams/team-1/workflow-states", None),
        ("get", "/api/v1/workspaces/workspace-1/teams/team-1/cycles", None),
        ("get", "/api/v1/workspaces/workspace-1/teams/team-1/labels", None),
        ("get", "/api/v1/workspaces/workspace-1/teams/team-1/issues", None),
        ("get", "/api/v1/workspaces/workspace-1/teams/team-1/projects", None),
        ("post", "/api/v1/workspaces/workspace-1/teams/team-1/projects", {"name": "Launch"}),
        ("get", "/api/v1/workspaces/workspace-1/teams/team-1/projects/project-1", None),
        ("get", "/api/v1/workspaces/workspace-1/teams/team-1/summary", None),
        ("get", "/api/v1/workspaces/workspace-1/issues/KEY-1/collaboration", None),
        ("get", "/api/v1/workspaces/workspace-1/relation-types", None),
        ("get", "/api/v1/workspaces/workspace-1/issues/KEY-1/relations", None),
        ("post", "/api/v1/workspaces/workspace-1/issues/KEY-1/relations", {"relation_type_id": "type-1", "target_issue_key": "KEY-2"}),
        ("get", "/api/v1/workspaces/workspace-1/views", None),
        ("get", "/api/v1/me/inbox", None),
        ("get", "/api/v1/workspaces/workspace-1/issues/CORE-1", None),
        ("get", "/api/v1/workspaces/workspace-1/issues/CORE-1/activity", None),
        ("post", "/api/v1/workspaces/workspace-1/issues/CORE-1/comments", {"body": "Hello"}),
        ("get", "/api/v1/me/issues", None),
    ],
)
def test_every_business_route_requires_access_token(method, path, json_body):
    response = client.request(method, path, json=json_body)
    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"
    assert response.headers["www-authenticate"] == "Bearer"


def test_authentication_runs_before_business_service_logic():
    class TrackingUserService:
        called = False

        def provision_identity(self, _principal):
            self.called = True
            raise AssertionError("identity provisioning must not run without authentication")

        def list(self, **_kwargs):
            self.called = True
            raise AssertionError("handler logic must not run without authentication")

    service = TrackingUserService()
    app.dependency_overrides[get_user_service] = lambda: service
    try:
        response = client.get("/users")
    finally:
        app.dependency_overrides.pop(get_user_service)

    assert response.status_code == 401
    assert service.called is False


def test_valid_identity_is_provisioned_before_business_logic():
    response = client.get("/users/me", headers=bearer())

    assert response.status_code == 200
    assert response.json()["email"] == "ada@example.com"
    assert response.json()["auth_subject"] == "4d067f9e-e915-43e2-bd2a-1f03da788bbb"
    users = client.get("/users", headers=bearer()).json()
    assert [user["email"] for user in users] == ["ada@example.com"]


def test_invalid_token_is_rejected():
    response = client.get("/users/me", headers=bearer("invalid"))
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired access token"


def test_authenticated_user_cannot_modify_another_profile():
    own = client.get("/users/me", headers=bearer()).json()
    response = client.patch(
        f"/users/{own['id'] + 1}",
        headers=bearer(),
        json={"name": "Not allowed"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "You may only modify your own profile"


def _base64url_uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_real_verifier_enforces_signature_issuer_audience_and_type():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_numbers = private_key.public_key().public_numbers()
    pyjwk = jwt.PyJWK.from_dict(
        {
            "kty": "RSA",
            "kid": "test-key",
            "alg": "RS256",
            "use": "sig",
            "n": _base64url_uint(public_numbers.n),
            "e": _base64url_uint(public_numbers.e),
        }
    )

    class StaticJwksClient:
        def get_signing_key_from_jwt(self, _token):
            return pyjwk

    now = datetime.now(timezone.utc)
    claims = {
        "iss": settings.auth_issuer,
        "sub": str(uuid.uuid4()),
        "aud": settings.auth_audience,
        "client_id": settings.auth_client_id,
        "email": "security@example.com",
        "name": "Security Test",
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": now + timedelta(minutes=5),
    }
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    token = jwt.encode(
        claims,
        private_pem,
        algorithm="RS256",
        headers={"kid": "test-key", "typ": "at+jwt"},
    )

    principal = AccessTokenVerifier(StaticJwksClient()).verify(token)
    assert principal.email == "security@example.com"

    wrong_audience = jwt.encode(
        {**claims, "aud": "another-api"},
        private_pem,
        algorithm="RS256",
        headers={"kid": "test-key", "typ": "at+jwt"},
    )
    with pytest.raises(InvalidAccessToken):
        AccessTokenVerifier(StaticJwksClient()).verify(wrong_audience)

    wrong_client = jwt.encode(
        {**claims, "client_id": "another-client"},
        private_pem,
        algorithm="RS256",
        headers={"kid": "test-key", "typ": "at+jwt"},
    )
    with pytest.raises(InvalidAccessToken):
        AccessTokenVerifier(StaticJwksClient()).verify(wrong_client)

    too_long = jwt.encode(
        {**claims, "exp": now + timedelta(minutes=16)},
        private_pem,
        algorithm="RS256",
        headers={"kid": "test-key", "typ": "at+jwt"},
    )
    with pytest.raises(InvalidAccessToken):
        AccessTokenVerifier(StaticJwksClient()).verify(too_long)


def test_openapi_fails_closed_for_every_business_operation():
    schema = client.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["AccessToken"] == {
        "type": "http",
        "description": "Short-lived JWT issued by Zhitong Auth Service",
        "scheme": "bearer",
    }
    for path, path_item in schema["paths"].items():
        for method, operation in path_item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            # The inbound GitHub endpoint is the sole non-user-JWT product
            # operation. It authenticates the raw request with GitHub's HMAC
            # signature, owner/hook allowlists, and delivery-id deduplication.
            if path == "/health" or path.startswith("/auth/") or path == "/webhooks/github":
                assert operation.get("security") in (None, [])
            else:
                assert operation.get("security") == [{"AccessToken": []}], (
                    f"{method.upper()} {path} must require authentication"
                )
