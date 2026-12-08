"""Background IST scheduler & CLI runner for daily celebration auto-wishes."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
from datetime import date, datetime, time

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.services.celebration_auto_wish_service import (
    CelebrationAutoWishService,
    ist_now,
)
from app.services.celebration_service import CelebrationService

logger = logging.getLogger(__name__)

_SCHEDULE_GRACE_SECONDS = 900  # 15-minute window starting at auto_wish_time (IST)


def is_within_schedule_window(
    now_ist: datetime,
    auto_wish_time: str,
    *,
    grace_seconds: int = _SCHEDULE_GRACE_SECONDS,
) -> bool:
    """True when ``now_ist`` is within ``[scheduled, scheduled + grace_seconds)``."""
    try:
        hour_str, min_str = auto_wish_time.strip().split(":")
        sched_time = time(int(hour_str), int(min_str))
    except Exception:
        return False

    scheduled_dt = datetime.combine(now_ist.date(), sched_time, tzinfo=now_ist.tzinfo)
    elapsed = (now_ist - scheduled_dt).total_seconds()
    return 0 <= elapsed < grace_seconds


class CelebrationScheduler:
    """In-process asyncio loop that checks IST schedule and triggers auto-wishes."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_triggered: tuple[date, str] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="celebration-scheduler")
        logger.info("Celebration auto-wish scheduler started (IST)")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop_event.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        logger.info("Celebration auto-wish scheduler stopped")

    async def tick(self) -> dict | None:
        """Run one scheduler evaluation tick (callable directly in tests)."""
        now_ist = ist_now()
        async with self._session_factory() as session:
            cfg = await CelebrationService(session).get_settings()
            if not cfg.auto_wish_enabled:
                return None

            if not is_within_schedule_window(now_ist, cfg.auto_wish_time):
                return None

            run_key = (now_ist.date(), cfg.auto_wish_time)
            if self._last_triggered == run_key:
                return None

            summary = await CelebrationAutoWishService(session).run(
                target_date=now_ist.date(),
                respect_schedule=True,
            )
            self._last_triggered = run_key
            return summary.to_dict()

    async def _run_loop(self) -> None:
        settings = get_settings()
        poll_seconds = max(10, int(settings.celebration_scheduler_poll_seconds))
        while not self._stop_event.is_set():
            try:
                result = await self.tick()
                if result and not result.get("skipped"):
                    logger.info("Celebration auto-wish run complete: %s", result)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Celebration auto-wish scheduler tick failed")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_seconds)
            except TimeoutError:
                continue


async def _run_cli(
    *,
    target_date: date | None = None,
    dry_run: bool = False,
    respect_schedule: bool = False,
) -> int:
    from app.database import async_session_factory, engine

    try:
        async with async_session_factory() as session:
            summary = await CelebrationAutoWishService(session).run(
                target_date=target_date,
                dry_run=dry_run,
                respect_schedule=respect_schedule,
            )
        print(summary.to_dict())
        return 0
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run daily celebration auto-wish job (IST)."
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Optional YYYY-MM-DD date override (defaults to today in IST).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview matching celebrations without sending or logging.",
    )
    parser.add_argument(
        "--respect-schedule",
        action="store_true",
        help="Skip if current IST time is earlier than configured auto_wish_time.",
    )
    args = parser.parse_args()
    parsed_date = date.fromisoformat(args.date) if args.date else None
    raise SystemExit(
        asyncio.run(
            _run_cli(
                target_date=parsed_date,
                dry_run=args.dry_run,
                respect_schedule=args.respect_schedule,
            )
        )
    )


if __name__ == "__main__":
    main()
