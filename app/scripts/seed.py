from __future__ import annotations

import asyncio

import structlog
from sqlalchemy import select

import app.core.models_registry  # noqa: F401
from app.auth.service import ensure_admin_user
from app.brands.models import Brand
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_maker
from app.core.logging import configure_logging

logger = structlog.get_logger(__name__)

SAMPLE_BRAND_SLUG = "savanna-craft"
SAMPLE_BRAND_GUIDE: dict[str, object] = {
    "voice": "friendly, concise, Kenyan English with light Sheng",
    "banned_words": ["cheap", "guaranteed"],
    "hashtags": {
        "always": ["#SavannaCraft"],
        "pool": ["#Nairobi", "#Kenya", "#MadeInKenya"],
    },
    "emoji_rules": "max 2 per caption, never in the first line",
    "cta_patterns": ["DM us to order", "Link in bio"],
    "examples": [
        {
            "platform": "instagram",
            "caption": "Handcrafted leather built for Nairobi hustle.\nCarry timeless style every day ✨\nDM us to order #SavannaCraft #Nairobi",
        },
        {
            "platform": "facebook",
            "caption": "Every stitch tells a story from our Nairobi workshop. Built to last for work and weekend.\nDM us to order #SavannaCraft #MadeInKenya",
        },
    ],
}


async def run_seed(settings: Settings | None = None) -> tuple[str, str]:
    """Idempotently seed the initial admin user and sample brand."""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    engine = create_db_engine(cfg.database_url)
    session_maker = create_session_maker(engine)
    try:
        async with session_maker() as session:
            admin = await ensure_admin_user(
                session,
                email=str(cfg.admin_email),
                plain_password=cfg.admin_password.get_secret_value(),
            )

            existing_brand = (
                await session.execute(select(Brand).where(Brand.slug == SAMPLE_BRAND_SLUG))
            ).scalar_one_or_none()

            if existing_brand is None:
                brand = Brand(
                    name="Savanna Craft",
                    slug=SAMPLE_BRAND_SLUG,
                    guide=dict(SAMPLE_BRAND_GUIDE),
                    drive_inbox_folder_id="replace-with-drive-inbox-folder-id",
                    drive_processed_folder_id="replace-with-drive-processed-folder-id",
                    is_active=True,
                    automation_mode="approval_required",
                    daily_run_time=None,
                    timezone="Africa/Nairobi",
                )
                session.add(brand)
                await session.commit()
                await session.refresh(brand)
            else:
                brand = existing_brand

            await logger.ainfo(
                "seed_completed",
                admin_email=admin.email,
                brand_slug=brand.slug,
            )
            return admin.email, brand.slug
    finally:
        await engine.dispose()


def main() -> None:
    asyncio.run(run_seed())


if __name__ == "__main__":
    main()
