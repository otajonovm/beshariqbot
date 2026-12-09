"""Issiq yo'l: klassifikatsiya (CPU) → dublikat (xotira) → sendMessage.

Sweep guruhlarda admin emas → darhol o'chirish + asosiy guruhga o'tkazish.
Baza, statistika va admin ogohlantirishi yuborilgandan keyin fonda yoziladi.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from bot.config import settings
from bot.relay import policy
from bot.relay.admins import admin_cache
from bot.relay.card import RelayCard, render
from bot.relay.dedup import Dedup
from bot.relay.detect import classify, extract_phones
from bot.relay.drivers import driver_cache
from bot.relay.gate import rejection_reason
from bot.relay.outbound import OutboundQueue
from bot.relay.store import save_hit
from bot.services import app_settings
from bot.services.notify import notify_admins

logger = logging.getLogger(__name__)

dedup = Dedup()
outbound = OutboundQueue(limit=settings.relay_rate_per_minute, window=60.0)
_tasks: set[asyncio.Task[Any]] = set()
_seen: dict[int, dict[str, str]] = {}
_last_alert = 0.0
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_finish)


def _finish(task: asyncio.Task[Any]) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("relay background: %s", exc)


def note_group(chat_id: int, title: str, status: str | None = None) -> None:
    prev = _seen.get(chat_id)
    _seen[chat_id] = {
        "title": title or (prev["title"] if prev else ""),
        "status": status if status is not None else (prev["status"] if prev else ""),
    }
    if len(_seen) > 100:
        oldest = next(iter(_seen))
        if oldest != chat_id:
            _seen.pop(oldest, None)


def seen_group_ids() -> list[int]:
    """Bot xabar ko'rgan / qo'shilgan guruh ID lari."""
    return list(_seen.keys())


def _main_id() -> int:
    """Asosiy guruh: panelda o'zgartirilgan bo'lsa shu, aks holda config."""
    return app_settings.resolved_main_group_id()


def groups_overview() -> str:
    main_id = _main_id()
    sources = settings.resolved_source_group_ids
    sweep = sorted(policy.sweep_chat_ids(settings.resolved_sweep_group_ids))
    lines = [
        "🚕 <b>Yo'naltirish</b>",
        f"Asosiy guruh: <code>{main_id}</code>",
    ]
    if sources is None:
        lines.append("Manba: bot turgan barcha guruhlar (asosiy dan tashqari).")
    elif not sources:
        lines.append("Manba: yo'q. SOURCE_GROUP_IDS ni to'ldiring.")
    else:
        joined = ", ".join(f"<code>{item}</code>" for item in sources)
        lines.append(f"Manba: {joined}")
    if sweep:
        joined = ", ".join(f"<code>{item}</code>" for item in sweep)
        lines.append(f"Tozalash (admin emas → o'chirib o'tkazish): {joined}")
    if _seen:
        lines.append("Ko'rilgan guruhlar:")
        for chat_id, info in list(_seen.items())[:30]:
            title = html.escape(info.get("title") or "Guruh", quote=False)
            status = html.escape(info.get("status") or "xabar kelgan", quote=False)
            lines.append(f"• {title} — <code>{chat_id}</code> — {status}")
    return "\n".join(lines)


async def _alert(bot: Bot, text: str) -> None:
    global _last_alert
    now = time.monotonic()
    if now - _last_alert < 300:
        return
    _last_alert = now
    await notify_admins(bot, text)


def _message_body(message: Message) -> str:
    if message.text:
        return message.text
    if message.caption:
        return message.caption
    if message.contact is not None:
        phone = message.contact.phone_number or ""
        name = " ".join(
            part for part in (message.contact.first_name, message.contact.last_name) if part
        )
        return f"📞 Kontakt: {name} {phone}".strip()
    if message.location is not None:
        return "📍 Lokatsiya"
    if message.photo:
        return "🖼 Rasm"
    if message.video:
        return "🎬 Video"
    if message.voice or message.audio:
        return "🎤 Audio"
    if message.video_note:
        return "⏺ Video xabar"
    if message.document:
        return "📎 Fayl"
    if message.sticker:
        return "🔖 Stiker"
    if message.animation:
        return "🎞 GIF"
    return ""


def _has_payload(message: Message, body: str) -> bool:
    if body.strip():
        return True
    return any(
        (
            message.photo,
            message.video,
            message.document,
            message.voice,
            message.audio,
            message.video_note,
            message.sticker,
            message.animation,
            message.contact,
            message.location,
        )
    )


def _origin_only_markup(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup | None:
    """tg://user privacy xatosida faqat Asl xabar tugmasini qoldirish."""
    rows: list[list[InlineKeyboardButton]] = []
    for row in markup.inline_keyboard:
        kept = [
            btn
            for btn in row
            if (btn.url or "").startswith("https://t.me/")
        ]
        if kept:
            rows.append(kept)
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_relay_card(
    bot: Bot,
    chat_id: int,
    text: str,
    markup: InlineKeyboardMarkup,
) -> Any:
    """Kartani yuborish; BUTTON_USER* bo'lsa Asl xabar bilan qayta urinadi."""
    try:
        return await outbound.send(
            bot,
            chat_id=chat_id,
            text=text,
            reply_markup=markup,
            link_preview_options=_NO_PREVIEW,
        )
    except TelegramBadRequest as exc:
        err = str(exc).upper()
        if "BUTTON_USER" not in err and "USER_PRIVACY" not in err:
            raise
        fallback = _origin_only_markup(markup)
        logger.warning("relay contact button privacy chat=%s — fallback", chat_id)
        return await outbound.send(
            bot,
            chat_id=chat_id,
            text=text,
            reply_markup=fallback,
            link_preview_options=_NO_PREVIEW,
        )


_ALREADY_GONE = ("message to delete not found", "message_id_invalid")
_NO_RIGHTS = (
    "not enough rights",
    "can't be deleted",
    "chat_admin_required",
    "have no rights",
    "forbidden",
)

_SERVICE_ATTRS = (
    "new_chat_members",
    "left_chat_member",
    "new_chat_title",
    "new_chat_photo",
    "delete_chat_photo",
    "group_chat_created",
    "supergroup_chat_created",
    "channel_chat_created",
    "migrate_to_chat_id",
    "migrate_from_chat_id",
    "pinned_message",
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "video_chat_started",
    "video_chat_ended",
    "video_chat_scheduled",
    "video_chat_participants_invited",
    "message_auto_delete_timer_changed",
    "boost_added",
    "chat_background_set",
)


def _is_service_message(message: Message) -> bool:
    return any(getattr(message, attr, None) for attr in _SERVICE_ATTRS)


async def _persist_cannot_delete(chat_id: int) -> None:
    try:
        from sqlalchemy import update

        from bot.database.models import BotGroup, async_session_maker

        async with async_session_maker() as session:
            await session.execute(
                update(BotGroup).where(BotGroup.chat_id == chat_id).values(can_delete=False)
            )
            await session.commit()
    except Exception:
        logger.debug("can_delete DB ga yozilmadi chat=%s", chat_id, exc_info=True)


def _warn_no_delete_once(bot: Bot, chat_id: int, chat_title: str = "") -> None:
    """Botda o'chirish huquqi bo'lmagan guruh haqida adminga faqat bir marta xabar."""
    if not policy.mark_no_delete_warned(chat_id):
        return
    title = html.escape((chat_title or "").strip() or str(chat_id), quote=False)
    spawn(
        notify_admins(
            bot,
            "⚠️ Guruhda xabarni o'chirish huquqi yo'q — botga "
            "<b>Delete messages</b> huquqini bering. Bu guruh o'chirishdan o'tkazib yuboriladi.\n"
            f"Guruh: <b>{title}</b> (<code>{chat_id}</code>)",
        )
    )


async def _delete_fast(
    bot: Bot,
    chat_id: int,
    message_id: int,
    *,
    chat_title: str = "",
) -> bool:
    """True — o'chirildi (yoki allaqachon yo'q). Huquq yo'q bo'lsa kesh yangilanadi."""
    for attempt in range(2):
        try:
            await bot.delete_message(chat_id, message_id)
            return True
        except TelegramRetryAfter as exc:
            if attempt == 1:
                logger.warning("sweep o'chirilmadi (flood) chat=%s msg=%s", chat_id, message_id)
                return False
            await asyncio.sleep(float(exc.retry_after) + 0.05)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            err = str(exc).lower()
            if any(token in err for token in _ALREADY_GONE):
                return True
            if isinstance(exc, TelegramForbiddenError) or any(t in err for t in _NO_RIGHTS):
                policy.mark_cannot_delete(chat_id)
                spawn(_persist_cannot_delete(chat_id))
                _warn_no_delete_once(bot, chat_id, chat_title)
            logger.warning("sweep o'chirilmadi chat=%s msg=%s: %s", chat_id, message_id, exc)
            return False
    return False


def _collect_phones(message: Message, body: str, base: tuple[str, ...] | list[str]) -> list[str]:
    phones = list(base)
    contact = getattr(message, "contact", None)
    if contact is not None and getattr(contact, "phone_number", None):
        for p in extract_phones(contact.phone_number):
            if p not in phones:
                phones.append(p)
    if not phones:
        phones = extract_phones(body)
    return phones


async def _publish_sweep(
    bot: Bot,
    message: Message,
    body: str,
    phones: list[str],
) -> None:
    user = message.from_user
    chat = message.chat
    assert user is not None and chat is not None
    text, markup = render(
        RelayCard(
            user_id=user.id,
            full_name=user.full_name or "",
            username=user.username,
            chat_id=chat.id,
            chat_title=chat.title or "",
            chat_username=chat.username,
            message_id=message.message_id,
            body=body or "📎 Media",
            phones=phones,
            hide_origin=True,
            sent_at=getattr(message, "date", None),
        )
    )
    await _send_relay_card(bot, _main_id(), text, markup)


_TELEGRAM_SERVICE_IDS = frozenset({777000, 136817688, 1087968824})
_notice_at: dict[tuple[int, int], float] = {}
NOTICE_TTL_SEC = 20
NOTICE_COOLDOWN_SEC = 180


async def _should_ignore_sender(message: Message, bot: Bot) -> str | None:
    """None — oddiy yo'lovchi nomzodi. Aks holda o'chirilmasligi/relay qilinmasligi sababi."""
    if getattr(message, "edit_date", None) is not None:
        return "edited"
    if _is_service_message(message):
        return "service"
    if getattr(message, "sender_chat", None) is not None:
        return "sender-chat"
    user = message.from_user
    if user is None:
        return "no-user"
    if user.is_bot:
        return "bot"
    bot_id = getattr(bot, "id", None)
    if bot_id is not None and user.id == bot_id:
        return "self-bot"
    if user.id in _TELEGRAM_SERVICE_IDS:
        return "telegram-service"
    if user.id in settings.admin_ids:
        return "bot-admin"
    chat = message.chat
    if chat is not None and await admin_cache.is_admin(bot, chat.id, user.id):
        return "group-admin"
    if await driver_cache.is_driver(user.id):
        return "registered-driver"
    return None


def _is_real_reply(message: Message) -> bool:
    """Boshqa odam xabariga javob (forum mavzusiga kirish emas)."""
    reply = message.reply_to_message
    if reply is None:
        return False
    if getattr(reply, "forum_topic_created", None) is not None:
        return False
    if message.is_topic_message and reply.message_id == message.message_thread_id:
        return False
    return True


async def _notify_moved(bot: Bot, message: Message) -> None:
    """Yo'lovchiga qisqa xabar (o'zi o'chadi): so'rovi asosiy guruhga yuborildi."""
    if not settings.sweep_notice:
        return
    chat, user = message.chat, message.from_user
    if chat is None or user is None:
        return
    now = time.monotonic()
    key = (chat.id, user.id)
    if now - _notice_at.get(key, 0.0) < NOTICE_COOLDOWN_SEC:
        return
    _notice_at[key] = now
    if len(_notice_at) > 2000:
        for stale in [k for k, t in _notice_at.items() if now - t > NOTICE_COOLDOWN_SEC]:
            _notice_at.pop(stale, None)
    name = html.escape((user.full_name or "").strip() or "Yo'lovchi", quote=False)
    text = (
        f'✅ <a href="tg://user?id={user.id}">{name}</a>, so\'rovingiz haydovchilarga '
        "yuborildi. Tez orada siz bilan bog'lanishadi."
    )
    try:
        sent = await bot.send_message(
            chat.id,
            text,
            message_thread_id=message.message_thread_id if message.is_topic_message else None,
            link_preview_options=_NO_PREVIEW,
        )
        await asyncio.sleep(NOTICE_TTL_SEC)
        await bot.delete_message(chat.id, sent.message_id)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        logger.debug("sweep notice yuborilmadi/o'chmadi chat=%s", chat.id)


async def sweep_message(message: Message, bot: Bot) -> bool:
    """True — sweep guruhda qayta ishlandi (boshqa relay yo'liga o'tmasin).

    Tartib: asosiy guruhga YUBORISH → keyin o'chirish. Yuborilmasa xabar o'chirilmaydi
    (yo'lovchi so'rovi yo'qolmasin).
    """
    chat = message.chat
    if chat is None or chat.type not in {"group", "supergroup"}:
        return False
    if chat.id == _main_id():
        return False
    if not policy.sweep_enabled(chat.id, settings.resolved_sweep_group_ids):
        return False
    # Bot o'chira olmaydigan guruh — o'tkazib yuboriladi va adminga 1 marta ogohlantirish.
    if not policy.can_delete_here(chat.id):
        _warn_no_delete_once(bot, chat.id, chat.title or "")
        return False

    started = time.perf_counter()
    ignore_reason = await _should_ignore_sender(message, bot)
    if ignore_reason is not None:
        logger.debug(
            "sweep ignore chat=%s msg=%s reason=%s",
            chat.id,
            getattr(message, "message_id", None),
            ignore_reason,
        )
        return True
    # Boshqa odamga javob (haydovchi bilan muloqot) — tegmaymiz.
    if _is_real_reply(message):
        return True

    user = message.from_user
    assert user is not None

    note_group(chat.id, chat.title or "", "sweep")
    body = _message_body(message)
    if not _has_payload(message, body):
        return True

    # Faqat yo'lovchi so'rovi o'tadi — haydovchi/taksi e'loni 426 ga tushmasin.
    decision = classify(
        body,
        max_chars=settings.relay_max_chars,
        min_score=settings.relay_min_score,
    )
    if not decision.accept or decision.normalized.startswith("yangi buyurtma"):
        logger.debug(
            "sweep skip driver/other chat=%s p=%s d=%s reason=%s",
            chat.id,
            decision.passenger,
            decision.driver,
            decision.reason,
        )
        return True

    window = max(1, settings.dedup_minutes) * 60
    duplicate = dedup.claim(
        chat.id,
        message.message_id,
        user.id,
        decision.normalized,
        window_sec=window,
    )
    if duplicate is not None:
        logger.debug("sweep %s chat=%s msg=%s", duplicate, chat.id, message.message_id)
        return True

    phones = _collect_phones(message, body, decision.phones)
    try:
        # 1) asosiy guruhga yuborish
        await _publish_sweep(bot, message, body, phones)
    except Exception as exc:
        # Yuborilmadi → xabar o'chirilmaydi, keyingi urinish mumkin.
        dedup.release(
            chat.id,
            message.message_id,
            user.id,
            decision.normalized,
        )
        logger.exception("sweep yuborilmadi chat=%s msg=%s", chat.id, message.message_id)
        spawn(
            _alert(
                bot,
                "⚠️ Sweep yo'naltirish yuborilmadi (xabar o'chirilmadi). "
                f"Asosiy guruh: <code>{_main_id()}</code>\n"
                f"{html.escape(str(exc)[:300], quote=False)}",
            )
        )
        return True

    # 2) asl xabarni o'chirish (faqat yuborilgandan keyin)
    deleted = await _delete_fast(
        bot,
        chat.id,
        message.message_id,
        chat_title=chat.title or "",
    )
    if deleted:
        spawn(_notify_moved(bot, message))

    handle_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "sweep delay_ms=%s chat_id=%s message_id=%s user_id=%s deleted=%s",
        handle_ms,
        chat.id,
        message.message_id,
        user.id,
        deleted,
    )
    spawn(
        save_hit(
            chat_id=chat.id,
            message_id=message.message_id,
            title=chat.title or "",
            user_id=user.id,
            norm_text=decision.normalized[:420],
            handle_ms=handle_ms,
        )
    )
    return True


async def relay_message(message: Message, bot: Bot) -> None:
    from bot.services.feature_flags import is_enabled

    if not is_enabled("passenger_relay"):
        return

    if await sweep_message(message, bot):
        return

    started = time.perf_counter()
    chat = message.chat
    if chat is None or chat.type not in {"group", "supergroup"}:
        return
    note_group(chat.id, chat.title or "")
    user = message.from_user
    body = message.text if message.text is not None else (message.caption or "")
    # Guruh flagi (panel) bor bo'lsa — shu; yo'q bo'lsa eski SOURCE_GROUP_IDS mantiqi.
    flag = policy.relay_enabled(chat.id)
    if flag is False:
        logger.debug("relay skip %s relay-flag-off", chat.id)
        return
    source_ids = None if flag else settings.resolved_source_group_ids
    reason = rejection_reason(
        chat_type=chat.type,
        chat_id=chat.id,
        main_id=_main_id(),
        source_ids=source_ids,
        is_bot=bool(user is None or user.is_bot),
        text=body,
        edited=getattr(message, "edit_date", None) is not None,
    )
    if reason is not None or user is None:
        logger.debug("relay skip %s %s", chat.id, reason)
        return
    ignore_reason = await _should_ignore_sender(message, bot)
    if ignore_reason is not None:
        logger.debug("relay ignore chat=%s msg=%s reason=%s", chat.id, message.message_id, ignore_reason)
        return
    decision = classify(
        body,
        max_chars=settings.relay_max_chars,
        min_score=settings.relay_min_score,
    )
    if not decision.accept or decision.normalized.startswith("yangi buyurtma"):
        logger.debug(
            "relay no chat=%s p=%s d=%s reason=%s",
            chat.id,
            decision.passenger,
            decision.driver,
            decision.reason,
        )
        return
    window = max(1, settings.dedup_minutes) * 60
    duplicate = dedup.claim(chat.id, message.message_id, user.id, decision.normalized, window)
    if duplicate is not None:
        logger.debug("relay %s chat=%s msg=%s", duplicate, chat.id, message.message_id)
        return
    text, markup = render(
        RelayCard(
            user_id=user.id,
            full_name=user.full_name or "",
            username=user.username,
            chat_id=chat.id,
            chat_title=chat.title or "",
            chat_username=chat.username,
            message_id=message.message_id,
            body=body,
            phones=_collect_phones(message, body, decision.phones),
            sent_at=getattr(message, "date", None),
        )
    )
    main_id = _main_id()
    try:
        await _send_relay_card(bot, main_id, text, markup)
    except Exception as exc:
        dedup.release(chat.id, message.message_id, user.id, decision.normalized)
        logger.exception("relay yuborilmadi chat=%s msg=%s", chat.id, message.message_id)
        spawn(
            _alert(
                bot,
                "⚠️ Yo'naltirish yuborilmadi. Asosiy guruh: "
                f"<code>{main_id}</code>\n{html.escape(str(exc)[:300], quote=False)}",
            )
        )
        return
    handle_ms = int((time.perf_counter() - started) * 1000)
    since_ms = -1
    if message.date is not None:
        try:
            since_ms = max(0, int((datetime.now(UTC) - message.date).total_seconds() * 1000))
        except TypeError:
            since_ms = -1
    logger.info(
        "relay delay_ms=%s since_msg_ms=%s chat_id=%s message_id=%s user_id=%s p=%s d=%s",
        handle_ms,
        since_ms,
        chat.id,
        message.message_id,
        user.id,
        decision.passenger,
        decision.driver,
    )
    spawn(
        save_hit(
            chat_id=chat.id,
            message_id=message.message_id,
            title=chat.title or "",
            user_id=user.id,
            norm_text=decision.normalized,
            handle_ms=handle_ms,
        )
    )
