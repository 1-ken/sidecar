from __future__ import annotations

import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.errors import AuthenticationError

_JWT_ALGORITHM = "HS256"
_TOKEN_KIND_ACCESS = "access"  # noqa: S105
_TOKEN_KIND_APPROVAL = "approval_action"  # noqa: S105

_password_hasher = PasswordHasher()

ApprovalAction = Literal["approve", "reject"]


@dataclass(frozen=True, slots=True)
class ApprovalTokenClaims:
    jti: str
    asset_id: uuid.UUID
    action: ApprovalAction


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    try:
        return _password_hasher.verify(password_hash, plain_password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def constant_time_equals(left: str, right: str) -> bool:
    """Constant-time string comparison for static secrets."""
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def create_access_token(
    *,
    subject: str,
    secret: str,
    expires_minutes: int,
) -> str:
    """Create a signed JWT access token for an authenticated user."""
    now = datetime.now(UTC)
    payload = {
        "sub": subject,
        "kind": _TOKEN_KIND_ACCESS,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=expires_minutes)).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm=_JWT_ALGORITHM)


def decode_access_token(*, token: str, secret: str) -> str:
    """Decode and validate a JWT access token, returning the subject (user id)."""
    try:
        payload = jwt.decode(token, secret, algorithms=[_JWT_ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("Access token has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError("Invalid access token") from exc

    if payload.get("kind") != _TOKEN_KIND_ACCESS or not isinstance(payload.get("sub"), str):
        raise AuthenticationError("Invalid access token claims")
    return str(payload["sub"])


def create_approval_action_token(
    *,
    asset_id: uuid.UUID,
    action: ApprovalAction,
    secret: str,
    expires_hours: int,
) -> tuple[str, str]:
    """Create a signed, expiring, single-use approval/rejection token and its jti."""
    now = datetime.now(UTC)
    jti = str(uuid.uuid4())
    payload = {
        "jti": jti,
        "sub": str(asset_id),
        "act": action,
        "kind": _TOKEN_KIND_APPROVAL,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=expires_hours)).timestamp()),
    }
    encoded = jwt.encode(payload, secret, algorithm=_JWT_ALGORITHM)
    return encoded, jti


def decode_approval_action_token(*, token: str, secret: str) -> ApprovalTokenClaims:
    """Decode and validate a signed approval/rejection link token."""
    try:
        payload = jwt.decode(token, secret, algorithms=[_JWT_ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("Approval link has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError("Invalid approval link token") from exc

    if payload.get("kind") != _TOKEN_KIND_APPROVAL:
        raise AuthenticationError("Invalid approval token kind")

    raw_jti = payload.get("jti")
    raw_sub = payload.get("sub")
    raw_act = payload.get("act")
    if (
        not isinstance(raw_jti, str)
        or not isinstance(raw_sub, str)
        or raw_act not in ("approve", "reject")
    ):
        raise AuthenticationError("Malformed approval token claims")

    try:
        asset_uuid = uuid.UUID(raw_sub)
    except ValueError as exc:
        raise AuthenticationError("Malformed asset id in approval token") from exc

    action: ApprovalAction = "approve" if raw_act == "approve" else "reject"
    return ApprovalTokenClaims(jti=raw_jti, asset_id=asset_uuid, action=action)
