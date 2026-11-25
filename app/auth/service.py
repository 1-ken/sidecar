from __future__ import annotations

import time
import uuid
from collections import defaultdict, deque

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User
from app.core.config import Settings
from app.core.errors import AuthenticationError, RateLimitExceededError
from app.core.security import create_access_token, hash_password, verify_password


class LoginRateLimiter:
    """In-memory sliding-window rate limiter for /auth/login attempts."""

    def __init__(self, max_attempts: int = 10, window_seconds: float = 60.0) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def check_and_record(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._buckets[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_attempts:
            raise RateLimitExceededError(
                "Too many login attempts; please try again shortly",
                details={"retry_after_seconds": int(self.window_seconds)},
            )
        bucket.append(now)

    def reset(self, key: str) -> None:
        self._buckets.pop(key, None)


async def get_user_by_id(session: AsyncSession, user_id: uuid.UUID) -> User | None:
    result = await session.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    normalized = email.strip().lower()
    result = await session.execute(select(User).where(User.email == normalized))
    return result.scalar_one_or_none()


async def ensure_admin_user(
    session: AsyncSession,
    *,
    email: str,
    plain_password: str,
) -> User:
    """Idempotently create or return the initial active admin user."""
    normalized = email.strip().lower()
    existing = await get_user_by_email(session, normalized)
    if existing is not None:
        return existing

    admin = User(
        email=normalized,
        password_hash=hash_password(plain_password),
        is_active=True,
    )
    session.add(admin)
    await session.commit()
    await session.refresh(admin)
    return admin


async def authenticate_and_issue_token(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    settings: Settings,
    rate_limiter: LoginRateLimiter,
    client_key: str,
) -> tuple[str, int]:
    """Verify credentials with rate limiting and return (jwt, expires_in_seconds)."""
    bucket_key = f"{client_key}:{email.strip().lower()}"
    rate_limiter.check_and_record(bucket_key)

    user = await get_user_by_email(session, email)
    if user is None or not user.is_active:
        raise AuthenticationError("Invalid email or password")

    if not verify_password(password, user.password_hash):
        raise AuthenticationError("Invalid email or password")

    rate_limiter.reset(bucket_key)
    token = create_access_token(
        subject=str(user.id),
        secret=settings.jwt_secret.get_secret_value(),
        expires_minutes=settings.access_token_minutes,
    )
    return token, settings.access_token_minutes * 60
