from __future__ import annotations

from fastapi import APIRouter, Request, status

from app.auth.schemas import LoginRequest, TokenResponse
from app.auth.service import authenticate_and_issue_token
from app.core.deps import CurrentSettings, DBSession, LoginLimiterDep

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/login",
    response_model=TokenResponse,
    status_code=status.HTTP_200_OK,
)
async def login(
    payload: LoginRequest,
    request: Request,
    session: DBSession,
    settings: CurrentSettings,
    rate_limiter: LoginLimiterDep,
) -> TokenResponse:
    client_host = request.client.host if request.client else "unknown"
    access_token, expires_in = await authenticate_and_issue_token(
        session,
        email=str(payload.email),
        password=payload.password,
        settings=settings,
        rate_limiter=rate_limiter,
        client_key=client_host,
    )
    return TokenResponse(
        access_token=access_token,
        expires_in_seconds=expires_in,
    )
