from __future__ import annotations

from datetime import UTC, datetime

from app.approvals.schemas import ApproveAssetRequest


def test_approve_asset_request_normalizes_naive_scheduled_for_to_utc() -> None:
    req = ApproveAssetRequest(scheduled_for=datetime(2027, 1, 20, 14, 30))
    assert req.scheduled_for is not None
    assert req.scheduled_for.tzinfo == UTC
