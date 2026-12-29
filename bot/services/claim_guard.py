"""Buyurtma claim: payload, lock, takroriy update va trace log.

Maxfiy ma'lumot, telefon va ism logga yozilmaydi.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update

logger = logging.getLogger("bot.claim")

# Telegram start payload: A-Z a-z 0-9 _ - , uzunligi 1..64
_CLAIM_PAYLOAD = re.compile(r"^claim_(\d{1,18})$")
_UPDATE_KEEP = 4096
_UPDATE_TTL_SEC = 15 * 60

_seen_updates: OrderedDict[int, float] = OrderedDict()
_order_locks: dict[int, asyncio.Lock] = {}
_order_lock_guard = asyncio.Lock()


def parse_claim_payload(payload: str | None) -> int | None:
    """To'g'ri claim_<id> bo'lsa order id, aks holda None."""
    raw = (payload or "").strip()
    if not raw or len(raw) > 64:
        return None
    match = _CLAIM_PAYLOAD.fullmatch(raw)
    if match is None:
        return None
    try:
        order_id = int(match.group(1))
    except ValueError:
        return None
    if order_id <= 0:
        return None
    return order_id


def looks_like_claim_payload(payload: str | None) -> bool:
    return (payload or "").strip().startswith("claim_")


def new_trace_id() -> str:
    return uuid.uuid4().hex[:12]


def claim_log(trace_id: str, stage: str, **fields: Any) -> None:
    safe = {key: value for key, value in fields.items() if value is not None}
    logger.info("claim trace=%s stage=%s %s", trace_id, stage, safe)


def remember_update(update_id: int) -> bool:
    """True — birinchi marta. False — shu update_id allaqachon ko'rilgan."""
    now = time.monotonic()
    cutoff = now - _UPDATE_TTL_SEC
    while _seen_updates:
        _oldest_id, seen_at = next(iter(_seen_updates.items()))
        if seen_at >= cutoff and len(_seen_updates) < _UPDATE_KEEP:
            break
        _seen_updates.popitem(last=False)
    if update_id in _seen_updates:
        return False
    _seen_updates[update_id] = now
    while len(_seen_updates) > _UPDATE_KEEP:
        _seen_updates.popitem(last=False)
    return True


def reset_claim_guard() -> None:
    """Faqat testlar uchun."""
    _seen_updates.clear()
    _order_locks.clear()


async def order_lock(order_id: int) -> asyncio.Lock:
    async with _order_lock_guard:
        lock = _order_locks.get(order_id)
        if lock is None:
            lock = asyncio.Lock()
            _order_locks[order_id] = lock
        return lock


class UpdateDedupMiddleware(BaseMiddleware):
    """Bir xil Telegram update_id qayta kelsa, handler ishlamaydi."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Update):
            if not remember_update(event.update_id):
                logger.info("duplicate update skipped update_id=%s", event.update_id)
                return None
            data["event_update"] = event
        return await handler(event, data)
