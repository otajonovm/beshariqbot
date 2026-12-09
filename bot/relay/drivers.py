"""Ro'yxatdan o'tgan haydovchilarni xotirada keshlash — issiq yo'lda DB kutmaslik uchun."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable

from sqlalchemy import select

from bot.database.models import Driver, DriverStatus, async_session_maker

logger = logging.getLogger(__name__)

Clock = Callable[[], float]
_EXCLUDED_STATUSES = (DriverStatus.DELETED.value, DriverStatus.REJECTED.value)


class DriverCache:
    """DB'dagi ro'yxatdan o'tgan haydovchilar ID keshi (TTL bilan)."""

    def __init__(self, *, ttl: float = 120.0, monotonic: Clock | None = None) -> None:
        self.ttl = ttl
        self._now = monotonic or time.monotonic
        self._ids: set[int] = set()
        self._fetched: float | None = None
        self._lock = asyncio.Lock()

    def known_driver(self, user_id: int) -> bool | None:
        """True/False — kesh yangi. None — hali yuklanmagan yoki eskirgan."""
        if self._fetched is None:
            return None
        if self._now() - self._fetched >= self.ttl:
            return None
        return user_id in self._ids

    def load(self, driver_ids: Iterable[int]) -> None:
        self._ids = {int(uid) for uid in driver_ids}
        self._fetched = self._now()

    def mark(self, user_id: int, is_driver: bool = True) -> None:
        uid = int(user_id)
        if is_driver:
            self._ids.add(uid)
        else:
            self._ids.discard(uid)
        if self._fetched is None:
            self._fetched = self._now()

    def invalidate(self) -> None:
        self._fetched = None

    def clear(self) -> None:
        self._ids.clear()
        self._fetched = None

    async def refresh(self) -> set[int]:
        async with self._lock:
            # Lock ichida qayta tekshiramiz (parallel so'rovlar uchun)
            if self._fetched is not None and self._now() - self._fetched < self.ttl:
                return set(self._ids)
            try:
                async with async_session_maker() as session:
                    stmt = select(Driver.telegram_id).where(
                        Driver.deleted_at.is_(None),
                        Driver.status.notin_(_EXCLUDED_STATUSES),
                    )
                    rows = (await session.execute(stmt)).scalars().all()
                self._ids = {int(uid) for uid in rows}
                self._fetched = self._now()
            except Exception as exc:
                logger.warning("haydovchilar keshi yangilanmadi: %s", exc)
            return set(self._ids)

    async def is_driver(self, user_id: int) -> bool:
        known = self.known_driver(user_id)
        if known is not None:
            return known
        await self.refresh()
        return user_id in self._ids


driver_cache = DriverCache()
