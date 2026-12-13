"""Haydovchi lichkasidagi xom e'lonni guruhlarga yuborish."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardMarkup

from bot.config import settings
from bot.database.models import Driver
from bot.services.driver_card import (
    driver_announce_kb,
    format_driver_caption,
    resolve_announce_photo,
)


def _announce_markup(driver: Driver) -> InlineKeyboardMarkup | None:
    return driver_announce_kb(driver)

logger = logging.getLogger(__name__)

TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024


@dataclass(slots=True)
class RawPayload:
    text: str
    photo_file_id: str | None = None
    departure_text: str | None = None
    seats_hint: str | None = None
    direction: str | None = None


# telegram_id -> oxirgi muvaffaqiyatli e'lon
_last_raw: dict[int, RawPayload] = {}
# telegram_id -> soatlik yuborish vaqtlari (monotonic)
_post_times: dict[int, deque[float]] = defaultdict(deque)
# Bot kicked / forbidden guruhlar — e'lon targetidan chiqariladi
_unreachable_chats: set[int] = set()
_HOUR = 3600.0


def get_last_raw(driver_id: int) -> RawPayload | None:
    return _last_raw.get(driver_id)


def save_last_raw(driver_id: int, payload: RawPayload) -> None:
    _last_raw[driver_id] = RawPayload(
        text=payload.text,
        photo_file_id=payload.photo_file_id,
        departure_text=payload.departure_text,
        seats_hint=payload.seats_hint,
        direction=payload.direction,
    )


def check_post_limit(driver_id: int, now: float | None = None) -> tuple[bool, int]:
    """(ruxsat, qolgan_soniya). Limit ichida bo'lsa qolgan_soniya=0.

    DRIVER_POST_LIMIT_PER_HOUR <= 0 → limit yo'q (cheksiz).
    """
    limit = int(settings.driver_post_limit_per_hour)
    if limit <= 0:
        return True, 0
    now = time.monotonic() if now is None else now
    times = _post_times[driver_id]
    while times and now - times[0] >= _HOUR:
        times.popleft()
    if len(times) < limit:
        return True, 0
    wait = int(_HOUR - (now - times[0])) + 1
    return False, max(1, wait)


def record_post(driver_id: int, now: float | None = None) -> None:
    # Limit o'chiq bo'lsa sanash shart emas
    if int(settings.driver_post_limit_per_hour) <= 0:
        return
    _post_times[driver_id].append(time.monotonic() if now is None else now)


def compose_body(
    raw_text: str,
    driver: Driver,
    *,
    for_caption: bool = False,
    departure_text: str | None = None,
    seats_hint: str | None = None,
    direction: str | None = None,
) -> str:
    """Guruh stilidagi caption (preview va yuborish bir xil)."""
    _ = for_caption  # har doim caption limiti
    dep = departure_text if departure_text is not None else getattr(
        driver, "last_departure_text", None
    )
    return format_driver_caption(
        driver,
        raw_text,
        departure_text=dep,
        seats_hint=seats_hint,
        direction=direction or getattr(driver, "preferred_direction", None),
    )


def clear_unreachable_chat(chat_id: int) -> None:
    """Bot qayta admin bo'lganda e'lon targetiga qaytarish."""
    _unreachable_chats.discard(int(chat_id))


def post_targets(driver: Driver | None = None, *, auto: bool = False) -> list[int]:
    """Haydovchi e'lon guruhlari: DB flaglari (yangi guruhlar ham), env fallback.

    - Asosiy manba: bot_groups.flag_driver_posts / flag_auto_posts (xotira keshi)
    - Kesh bo'sh bo'lsa: SUPERGROUP_IDS / DRIVER_POST_GROUP_IDS (eski mantiq)
    - 426. Global (asosiy hub) chiqarilgan
    - multi_group o'chiq bo'lsa — faqat birinchi yetarli guruh
    - Kicked/forbidden guruhlar (_unreachable_chats) chiqariladi
    """
    from bot.relay import policy as relay_policy
    from bot.services.feature_flags import driver_feature_enabled

    cached = relay_policy.driver_post_ids(auto=auto)
    base = list(cached) if cached is not None else list(settings.resolved_driver_post_group_ids)
    targets = [cid for cid in base if cid not in _unreachable_chats]
    if driver is not None and not driver_feature_enabled("multi_group", driver):
        return targets[:1]
    return targets


async def resolve_post_targets(
    driver: Driver | None = None,
    *,
    auto: bool = False,
) -> list[int]:
    """Yuborishdan oldin DB dan yangilab target olish (yangi guruhlar darhol kiradi)."""
    from bot.database.models import async_session_maker
    from bot.services.bot_groups import driver_post_chat_ids, list_groups
    from bot.services.feature_flags import driver_feature_enabled

    try:
        async with async_session_maker() as session:
            groups = await list_groups(session)
            await session.commit()
        base = driver_post_chat_ids(groups, auto=auto)
    except Exception:
        logger.exception("driver post targets DB dan olinmadi — kesh/env")
        return post_targets(driver, auto=auto)

    targets = [cid for cid in base if cid not in _unreachable_chats]
    if driver is not None and not driver_feature_enabled("multi_group", driver):
        return targets[:1]
    return targets


async def _send_with_retry(
    bot: Bot,
    chat_id: int,
    text: str,
    photo_file_id: str | None,
    reply_markup: InlineKeyboardMarkup | None,
) -> int:
    """Yuboradi va message_id qaytaradi."""
    attempts = 0
    while True:
        try:
            if photo_file_id:
                msg = await bot.send_photo(
                    chat_id,
                    photo=photo_file_id,
                    caption=text or None,
                    reply_markup=reply_markup,
                )
            else:
                msg = await bot.send_message(chat_id, text, reply_markup=reply_markup)
            return int(msg.message_id)
        except TelegramRetryAfter as exc:
            attempts += 1
            delay = float(exc.retry_after) + 0.05
            logger.warning("driver raw 429 chat=%s retry_after=%s", chat_id, exc.retry_after)
            if attempts >= 4:
                raise
            await asyncio.sleep(delay)
        except TelegramNetworkError as exc:
            attempts += 1
            logger.warning("driver raw network chat=%s: %s", chat_id, exc)
            if attempts >= 3:
                raise
            await asyncio.sleep(0.25)


async def send_one(
    bot: Bot,
    chat_id: int,
    payload: RawPayload,
    driver: Driver,
) -> int:
    """Guruhga yuboradi, message_id qaytaradi."""
    text = compose_body(
        payload.text,
        driver,
        for_caption=True,
        departure_text=payload.departure_text,
        seats_hint=payload.seats_hint,
        direction=payload.direction,
    )
    photo = resolve_announce_photo(driver, payload.photo_file_id)
    markup = _announce_markup(driver)
    return await _send_with_retry(bot, chat_id, text, photo, markup)


async def _mark_unreachable_chat(chat_id: int, reason: str) -> None:
    """Kicked/forbidden guruhni DB dan e'lon targetidan chiqarish."""
    _unreachable_chats.add(chat_id)
    try:
        from bot.database.models import async_session_maker
        from bot.services.bot_groups import mark_group_unreachable

        async with async_session_maker() as session:
            await mark_group_unreachable(session, chat_id, reason=reason)
            await session.commit()
    except Exception:
        logger.exception("unreachable mark fail chat=%s", chat_id)


def _is_unreachable_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "forbidden",
            "kicked",
            "bot was kicked",
            "chat not found",
            "bot is not a member",
            "have no rights",
            "not enough rights",
        )
    )


async def post_to_main(
    bot: Bot,
    driver: Driver,
    payload: RawPayload,
) -> tuple[int | None, str | None, int | None]:
    """Birinchi muvaffaqiyatli guruhga darhol. (chat_id, error, message_id).

    Birinchi target kicked bo'lsa — keyingilarini sinab ko'radi.
    """
    targets = await resolve_post_targets(driver)
    if not targets:
        return None, "Guruhlar sozlanmagan", None
    last_err: str | None = None
    last_chat: int | None = None
    for main in targets:
        last_chat = main
        try:
            mid = await send_one(bot, main, payload, driver)
            # #region agent log
            try:
                from bot.debug_agent import agent_log

                agent_log(
                    "H8",
                    "driver_raw_post.py:post_to_main",
                    "posted_ok",
                    {"chat_id": main, "message_id": mid},
                    run_id="post-fix",
                )
            except Exception:
                pass
            # #endregion
            return main, None, mid
        except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, TelegramNetworkError) as exc:
            last_err = str(exc)
            logger.warning("raw post main fail %s: %s", main, exc)
            # #region agent log
            try:
                from bot.debug_agent import agent_log

                agent_log(
                    "H8",
                    "driver_raw_post.py:post_to_main",
                    "target_fail_try_next",
                    {"chat_id": main, "error": last_err[:180]},
                    run_id="post-fix",
                )
            except Exception:
                pass
            # #endregion
            if _is_unreachable_error(exc):
                await _mark_unreachable_chat(main, reason=last_err[:200])
            # 429 — keyingiga o'tmasdan qaytaramiz (rate limit)
            if isinstance(exc, TelegramRetryAfter):
                return main, last_err, None
            continue
        except Exception as exc:  # noqa: BLE001
            logger.exception("raw post main unexpected %s", main)
            return main, str(exc), None
    return last_chat, last_err or "xato", None


async def post_to_rest(
    bot: Bot,
    driver: Driver,
    payload: RawPayload,
    *,
    skip_chat_ids: set[int] | None = None,
) -> tuple[list[int], list[tuple[int, str]], dict[int, int]]:
    """Qolgan guruhlarga parallel. Qaytaradi: ok, failed, {chat_id: message_id}."""
    skip = skip_chat_ids or set()
    rest = [cid for cid in await resolve_post_targets(driver) if cid not in skip]
    if not rest:
        return [], [], {}
    results = await asyncio.gather(
        *[_post_one_safe(bot, chat_id, payload, driver) for chat_id in rest],
        return_exceptions=False,
    )
    ok: list[int] = []
    failed: list[tuple[int, str]] = []
    ids: dict[int, int] = {}
    for chat_id, err, mid in results:
        if err is None and mid is not None:
            ok.append(chat_id)
            ids[chat_id] = mid
        else:
            failed.append((chat_id, err or "xato"))
    return ok, failed, ids


async def broadcast_raw(
    bot: Bot,
    driver: Driver,
    payload: RawPayload,
) -> tuple[list[int], list[tuple[int, str]]]:
    ok: list[int] = []
    failed: list[tuple[int, str]] = []

    main_id, main_err, _mid = await post_to_main(bot, driver, payload)
    if main_id is not None and main_err is None:
        ok.append(main_id)
    elif main_id is not None:
        failed.append((main_id, main_err or "xato"))

    skip = {main_id} if main_id is not None else set()
    rest_ok, rest_fail, _ids = await post_to_rest(bot, driver, payload, skip_chat_ids=skip)
    ok.extend(rest_ok)
    failed.extend(rest_fail)

    if ok:
        save_last_raw(driver.telegram_id, payload)
        record_post(driver.telegram_id)

    return ok, failed


async def _post_one_safe(
    bot: Bot,
    chat_id: int,
    payload: RawPayload,
    driver: Driver,
) -> tuple[int, str | None, int | None]:
    try:
        mid = await send_one(bot, chat_id, payload, driver)
        return chat_id, None, mid
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, TelegramNetworkError) as exc:
        logger.warning("raw post fail %s: %s", chat_id, exc)
        return chat_id, str(exc), None
    except Exception as exc:  # noqa: BLE001
        logger.exception("raw post unexpected %s", chat_id)
        return chat_id, str(exc), None


def format_result(ok: list[int], failed: list[tuple[int, str]]) -> str:
    lines = [f"✅ Yuborildi: <b>{len(ok)}</b> ta guruh"]
    if failed:
        lines.append(f"❌ Xato: <b>{len(failed)}</b> ta guruh")
        for chat_id, reason in failed[:8]:
            short = reason.replace("<", "").replace(">", "")
            if len(short) > 80:
                short = short[:77] + "..."
            lines.append(f"· <code>{chat_id}</code> — {short}")
        if len(failed) > 8:
            lines.append(f"· … va yana {len(failed) - 8} ta")
    return "\n".join(lines)
