from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import respx

from app.approvals.notifier import ApprovalLinks, EmailNotifier
from app.assets.models import Asset, Caption
from app.brands.models import Brand
from app.integrations.postiz import PostizClient


async def test_email_notifier_dev_fallback_and_smtp_dispatch() -> None:
    brand = Brand(
        id=uuid.uuid4(),
        name="Savanna Craft",
        slug="savanna-craft",
        guide={"voice": "warm"},
        drive_inbox_folder_id="in",
        drive_processed_folder_id="out",
    )
    asset = Asset(
        id=uuid.uuid4(),
        brand_id=brand.id,
        drive_file_id="f1",
        filename="bag.jpg",
        mime_type="image/jpeg",
        media_type="image",
        intent={},
        status="submitted",
    )
    caps = [
        Caption(
            id=uuid.uuid4(),
            asset_id=asset.id,
            platform="facebook",
            text="FB caption #SavannaCraft",
            version=1,
            status="submitted",
            attempts=1,
        ),
        Caption(
            id=uuid.uuid4(),
            asset_id=asset.id,
            platform="instagram",
            text="IG caption #SavannaCraft",
            version=1,
            status="submitted",
            attempts=1,
        ),
    ]

    # Dev fallback (no SMTP_HOST) returns False without touching network
    dev_notifier = EmailNotifier(
        smtp_host="",
        smtp_port=587,
        smtp_user="",
        smtp_password="",
        smtp_from="sidecar@example.com",
        smtp_use_tls=True,
        recipients=["team@example.com"],
    )
    delivered = await dev_notifier.send(
        brand=brand,
        asset=asset,
        captions=caps,
        links=ApprovalLinks(postiz_ui_url="http://localhost:4007"),
        mode="postiz_draft",
    )
    assert delivered is False

    # Configured SMTP host dispatches via smtplib.SMTP with STARTTLS + login
    smtp_notifier = EmailNotifier(
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="mailer",
        smtp_password="secret",
        smtp_from="sidecar@example.com",
        smtp_use_tls=True,
        recipients=["team@example.com"],
    )
    with patch("app.approvals.notifier.smtplib.SMTP") as mock_smtp_cls:
        smtp_instance = MagicMock()
        mock_smtp_cls.return_value.__enter__.return_value = smtp_instance
        sent = await smtp_notifier.send(
            brand=brand,
            asset=asset,
            captions=caps,
            links=ApprovalLinks(
                approve_url="http://localhost:8000/api/v1/approvals/action?token=a",
                reject_url="http://localhost:8000/api/v1/approvals/action?token=r",
            ),
            mode="sidecar",
        )
        assert sent is True
        smtp_instance.starttls.assert_called_once()
        smtp_instance.login.assert_called_once_with("mailer", "secret")
        smtp_instance.send_message.assert_called_once()


@respx.mock
async def test_postiz_multipart_upload_file(tmp_path: Path) -> None:
    base = "http://postiz.test/api/public/v1"
    sample = tmp_path / "photo.jpg"
    await asyncio.to_thread(sample.write_bytes, b"\xff\xd8\xff\xe0jpeg-content")

    respx.post(f"{base}/upload").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "media-uuid-1",
                "name": "photo.jpg",
                "path": "/uploads/2026/11/photo.jpg",
            },
        )
    )

    client = PostizClient(base_url=base, api_key="raw-key")
    try:
        uploaded = await client.upload_file(sample, mime_type="image/jpeg")
        assert uploaded.id == "media-uuid-1"
        assert uploaded.path == "/uploads/2026/11/photo.jpg"
    finally:
        await client.aclose()
