from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Query, Request, status

from app.approvals.schemas import ApprovalActionResponse
from app.approvals.service import consume_signed_approval_link
from app.assets.state import AssetStatus
from app.core.deps import CurrentSettings, DBSession, PostizClientDep
from app.worker.jobs.submit import submit_approved_asset

approvals_router = APIRouter(prefix="/approvals", tags=["approvals"])


@approvals_router.get(
    "/action",
    response_model=ApprovalActionResponse,
    status_code=status.HTTP_200_OK,
)
@approvals_router.post(
    "/action",
    response_model=ApprovalActionResponse,
    status_code=status.HTTP_200_OK,
)
async def execute_signed_approval_link_route(
    token: Annotated[str, Query(min_length=10)],
    request: Request,
    background_tasks: BackgroundTasks,
    session: DBSession,
    settings: CurrentSettings,
    postiz: PostizClientDep,
    reason: Annotated[str | None, Query(max_length=1000)] = None,
    scheduled_for: Annotated[datetime | None, Query()] = None,
) -> ApprovalActionResponse:
    result = await consume_signed_approval_link(
        session,
        token=token,
        settings=settings,
        reason=reason,
        scheduled_for=scheduled_for,
    )
    if result.status == AssetStatus.APPROVED:
        session_maker = request.app.state.session_maker
        background_tasks.add_task(
            submit_approved_asset,
            session_maker,
            asset_id=result.asset_id,
            postiz=postiz,
        )
    return result
