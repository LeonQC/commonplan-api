import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends
from app.config import settings
from app.browser_session import BrowserAuthSession
from app.repositories.browser_auth_session_repository import (
    BrowserAuthSessionRepository,
    BrowserAuthSessionRepositoryDep,
)


class InvalidBrowserSession(Exception):
    pass


@dataclass(frozen=True)
class SessionCookie:
    value: str
    max_age: int


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes; PostgreSQL stores timezone-aware values.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _absolute_deadline(created: datetime) -> datetime:
    return _utc(created) + timedelta(seconds=settings.bff_session_absolute_seconds)


def _rotation_deadline(created: datetime, now: datetime) -> datetime:
    return min(_absolute_deadline(created), now + timedelta(seconds=settings.refresh_token_max_age_seconds))


def _cookie(session_id: str, deadline: datetime, now: datetime) -> SessionCookie:
    return SessionCookie(session_id, max(0, int((deadline - now).total_seconds())))


def hash_session_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


class BrowserAuthSessionService:
    def __init__(
        self,
        repository: BrowserAuthSessionRepository,
    ):
        self.repository = repository
        key = base64.urlsafe_b64encode(
            hashlib.sha256(settings.bff_token_encryption_secret.encode("utf-8")).digest()
        )
        self.cipher = Fernet(key)

    def create(self, *, auth_subject: str, refresh_token: str, access_token: str) -> SessionCookie:
        session_id = secrets.token_urlsafe(32)
        now = _now()
        deadline = _rotation_deadline(now, now)
        self.repository.add(
            BrowserAuthSession(
                session_hash=hash_session_id(session_id),
                auth_subject=auth_subject,
                encrypted_refresh_token=self._encrypt(refresh_token),
                encrypted_access_token=self._encrypt(access_token),
                created_at=now,
                updated_at=now,
                expires_at=deadline,
            )
        )
        self.repository.save_changes()
        return _cookie(session_id, deadline, now)

    def _active_session(self, session_id: str | None) -> tuple[BrowserAuthSession, datetime]:
        if not session_id:
            raise InvalidBrowserSession
        # Serialize activity and rotation so an old cookie cannot touch a rotated session.
        record = self.repository.get_for_update(hash_session_id(session_id))
        if record is None or record.revoked_at is not None:
            raise InvalidBrowserSession
        now = _now()
        deadline = min(
            _utc(record.expires_at),
            _absolute_deadline(record.created_at),
            _utc(record.updated_at) + timedelta(seconds=settings.bff_session_idle_seconds),
        )
        if now >= deadline:
            self.revoke(record)
            raise InvalidBrowserSession
        return record, now

    def access_token(self, session_id: str | None) -> str:
        record, now = self._active_session(session_id)
        if not record.encrypted_access_token:
            raise InvalidBrowserSession
        try:
            token = self.cipher.decrypt(record.encrypted_access_token.encode("ascii")).decode()
        except InvalidToken as exc:
            raise InvalidBrowserSession from exc
        record.updated_at = now
        self.repository.save_changes()
        return token

    def load_for_refresh(self, session_id: str | None) -> tuple[BrowserAuthSession, str]:
        record, _ = self._active_session(session_id)
        try:
            refresh_token = self.cipher.decrypt(
                record.encrypted_refresh_token.encode("ascii")
            ).decode("utf-8")
        except InvalidToken as exc:
            self.revoke(record)
            raise InvalidBrowserSession from exc
        return record, refresh_token

    def rotate(
        self, record: BrowserAuthSession, *, refresh_token: str, auth_subject: str, access_token: str
    ) -> SessionCookie:
        now = _now()
        deadline = _rotation_deadline(record.created_at, now)
        if now >= min(deadline, _utc(record.expires_at)):
            self.revoke(record)
            raise InvalidBrowserSession
        session_id = secrets.token_urlsafe(32)
        record.session_hash = hash_session_id(session_id)
        record.auth_subject = auth_subject
        record.encrypted_refresh_token = self._encrypt(refresh_token)
        record.encrypted_access_token = self._encrypt(access_token)
        record.updated_at = now
        record.expires_at = deadline
        self.repository.save_changes()
        return _cookie(session_id, deadline, now)

    def revoke(self, record: BrowserAuthSession) -> None:
        record.revoked_at = _now()
        self.repository.save_changes()

    def _encrypt(self, refresh_token: str) -> str:
        return self.cipher.encrypt(refresh_token.encode("utf-8")).decode("ascii")


def get_browser_auth_session_service(
    repository: BrowserAuthSessionRepositoryDep,
) -> BrowserAuthSessionService:
    return BrowserAuthSessionService(repository)


BrowserAuthSessionServiceDep = Annotated[
    BrowserAuthSessionService,
    Depends(get_browser_auth_session_service),
]
