from __future__ import annotations

import asyncio
import html
import smtplib
from collections.abc import Sequence
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

import structlog

from app.assets.models import Asset, Caption
from app.brands.models import Brand
from app.core.config import ApprovalMode, Settings

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ApprovalLinks:
    postiz_ui_url: str | None = None
    approve_url: str | None = None
    reject_url: str | None = None


class Notifier(Protocol):
    async def send(
        self,
        *,
        brand: Brand,
        asset: Asset,
        captions: Sequence[Caption],
        links: ApprovalLinks,
        mode: ApprovalMode = "postiz_draft",
    ) -> bool: ...


class EmailNotifier:
    """
    Email notifier using stdlib smtplib + EmailMessage via asyncio.to_thread.
    Falls back to structured JSON log output in dev/test when SMTP_HOST is empty.
    """

    def __init__(
        self,
        *,
        smtp_host: str,
        smtp_port: int,
        smtp_user: str,
        smtp_password: str,
        smtp_from: str,
        smtp_use_tls: bool,
        recipients: list[str],
    ) -> None:
        self.smtp_host = smtp_host.strip()
        self.smtp_port = smtp_port
        self.smtp_user = smtp_user.strip()
        self.smtp_password = smtp_password
        self.smtp_from = smtp_from.strip()
        self.smtp_use_tls = smtp_use_tls
        self.recipients = [r.strip() for r in recipients if r.strip()]

    def _build_message(
        self,
        *,
        brand: Brand,
        asset: Asset,
        captions: Sequence[Caption],
        links: ApprovalLinks,
        mode: ApprovalMode,
    ) -> EmailMessage:
        subject = (
            f"New draft for {brand.name}: {asset.filename}"
            if mode == "postiz_draft"
            else f"Approval required for {brand.name}: {asset.filename}"
        )

        lines: list[str] = [
            f"Brand: {brand.name} ({brand.slug})",
            f"Asset: {asset.filename} ({asset.media_type})",
            "",
        ]
        html_blocks: list[str] = [
            f"<h3>{html.escape(subject)}</h3>",
            f"<p><strong>Brand:</strong> {html.escape(brand.name)}<br/>"
            f"<strong>File:</strong> {html.escape(asset.filename)}</p>",
        ]

        for cap in captions:
            lines.append(f"--- {cap.platform.upper()} (v{cap.version}) ---")
            lines.append(cap.text)
            lines.append("")
            escaped_text = html.escape(cap.text).replace("\n", "<br/>")
            html_blocks.append(
                f"<h4>{html.escape(cap.platform.upper())} (v{cap.version})</h4>"
                f"<blockquote style='border-left:3px solid #ccc;padding-left:10px;'>"
                f"{escaped_text}</blockquote>"
            )

        if mode == "postiz_draft" and links.postiz_ui_url:
            lines.append(f"Review, edit, or schedule in Postiz: {links.postiz_ui_url}")
            safe_url = html.escape(links.postiz_ui_url, quote=True)
            html_blocks.append(f"<p><a href='{safe_url}'>Open Postiz Calendar &amp; Drafts</a></p>")
        elif mode == "sidecar":
            if links.approve_url:
                lines.append(f"Approve: {links.approve_url}")
            if links.reject_url:
                lines.append(f"Reject:  {links.reject_url}")
            btn_parts: list[str] = []
            if links.approve_url:
                safe_app = html.escape(links.approve_url, quote=True)
                btn_parts.append(f"<a href='{safe_app}'><strong>Approve Captions</strong></a>")
            if links.reject_url:
                safe_rej = html.escape(links.reject_url, quote=True)
                btn_parts.append(f"<a href='{safe_rej}'>Reject Captions</a>")
            if btn_parts:
                html_blocks.append("<p>" + " &nbsp;|&nbsp; ".join(btn_parts) + "</p>")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.smtp_from
        msg["To"] = ", ".join(self.recipients)
        msg.set_content("\n".join(lines))
        msg.add_alternative("".join(html_blocks), subtype="html")
        return msg

    def _send_smtp_sync(self, msg: EmailMessage) -> None:
        if self.smtp_port == 465:
            with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=15) as server:
                if self.smtp_user:
                    server.login(self.smtp_user, self.smtp_password)
                server.send_message(msg)
            return

        with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=15) as server:
            if self.smtp_use_tls:
                server.starttls()
            if self.smtp_user:
                server.login(self.smtp_user, self.smtp_password)
            server.send_message(msg)

    async def send(
        self,
        *,
        brand: Brand,
        asset: Asset,
        captions: Sequence[Caption],
        links: ApprovalLinks,
        mode: ApprovalMode = "postiz_draft",
    ) -> bool:
        msg = self._build_message(
            brand=brand,
            asset=asset,
            captions=captions,
            links=links,
            mode=mode,
        )
        if not self.smtp_host:
            await logger.ainfo(
                "email_notification_dev_fallback",
                subject=str(msg["Subject"]),
                recipients=self.recipients,
                brand_slug=brand.slug,
                asset_id=str(asset.id),
                mode=mode,
                postiz_ui_url=links.postiz_ui_url,
                has_approve_link=links.approve_url is not None,
            )
            return False

        await asyncio.to_thread(self._send_smtp_sync, msg)
        await logger.ainfo(
            "email_notification_sent",
            subject=str(msg["Subject"]),
            recipients=self.recipients,
            brand_slug=brand.slug,
            asset_id=str(asset.id),
            mode=mode,
        )
        return True


def build_notifier(settings: Settings) -> Notifier:
    if settings.notify_channel == "email":
        return EmailNotifier(
            smtp_host=settings.smtp_host,
            smtp_port=settings.smtp_port,
            smtp_user=settings.smtp_user,
            smtp_password=settings.smtp_password.get_secret_value(),
            smtp_from=settings.smtp_from,
            smtp_use_tls=settings.smtp_use_tls,
            recipients=settings.notify_recipients,
        )
    msg = f"Notification channel '{settings.notify_channel}' is not yet configured"
    raise NotImplementedError(msg)
