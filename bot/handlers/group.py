"""Guruhdagi buyurtma kartochkasi, claim va guruh reytingi."""

from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.database.db_requests import (
    get_driver,
    get_order,
    record_order_driver_event,
    set_group_posts,
    take_order,
)
from bot.database.models import (
    ORDER_EVENT_ATTEMPT,
    ORDER_EVENT_SUCCESS,
    ORDER_EVENT_VIEW,
    Order,
    OrderStatus,
)
from bot.keyboards.inline_kb import claim_kb, deal_kb, preview_kb
from bot.services.notify import notify_admins

logger = logging.getLogger(__name__)
router = Router(name="group")


def _order_group_ids() -> list[int]:
    """Zakas faqat asosiy guruhga tushadi (panel/asosiy guruh sozlamasi)."""
    from bot.services import app_settings

    return [app_settings.resolved_main_group_id()]


async def create_driver_invite_links(_bot: Bot) -> list[str]:
    return [settings.primary_group_invite]


@router.my_chat_member()
async def on_bot_chat_member(event: ChatMemberUpdated) -> None:
    chat_type = event.chat.type
    if chat_type not in {"group", "supergroup", "channel"}:
        return
    from bot.relay.admins import admin_cache
    from bot.relay.service import note_group

    user = event.new_chat_member.user
    if user is not None and chat_type != "channel":
        admin_cache.apply_status(event.chat.id, user.id, event.new_chat_member.status)

    status = event.new_chat_member.status
    # Bot guruhdan chiqarilsa — e'lon/reklama targetidan olib tashlash
    if status in {"left", "kicked"}:
        # #region agent log
        try:
            from bot.debug_agent import agent_log

            agent_log(
                "H8",
                "group.py:on_bot_chat_member",
                "bot_left_or_kicked",
                {"chat_id": event.chat.id, "status": status, "title": event.chat.title},
            )
        except Exception:
            pass
        # #endregion
        try:
            from bot.database.models import async_session_maker
            from bot.services.bot_groups import mark_group_unreachable

            async with async_session_maker() as session:
                await mark_group_unreachable(
                    session, event.chat.id, reason=f"my_chat_member:{status}"
                )
                await session.commit()
        except Exception:
            logger.exception("Kicked guruh DB yangilanmadi %s", event.chat.id)
        await notify_admins(
            event.bot,
            f"🚫 Bot guruhdan chiqarildi ({status}):\n"
            f"<b>{event.chat.title or event.chat.id}</b>\n"
            f"ID: <code>{event.chat.id}</code>\n"
            f"E'lon/reklama shu guruhga bormaydi.",
        )
        return

    # Kanal: faqat admin/creator (member post qila olmaydi)
    if chat_type == "channel":
        if status not in {"administrator", "creator"}:
            return
    elif status not in {"administrator", "member", "creator"}:
        return

    note_group(event.chat.id, event.chat.title or "", status)
    known = event.chat.id in settings.group_ids
    kind = "kanal" if chat_type == "channel" else "guruh"
    logger.info(
        "Bot %sga qo'shildi: %s %s (%s)",
        kind,
        event.chat.id,
        event.chat.title,
        "ulangan" if known else "yangi",
    )
    title = event.chat.title or kind
    try:
        from bot.database.models import async_session_maker
        from bot.keyboards.inline_kb import admin_group_approve_kb
        from bot.services.bot_groups import refresh_group_meta, upsert_group

        async with async_session_maker() as session:
            g = await upsert_group(
                session,
                event.chat.id,
                title=title,
                approved=True,
                chat_type=chat_type,
            )
            # Admin bo'lsa — barcha guruh huquqlari / flaglar ochilsin
            is_admin = event.new_chat_member.status in {"administrator", "creator"}
            is_ch = chat_type == "channel"
            from bot.services import app_settings as _apps

            is_main = event.chat.id == _apps.resolved_main_group_id() and not is_ch
            g.flag_bot_ads = True
            if is_admin and not is_ch:
                g.flag_relay_source = not is_main
                g.flag_driver_posts = not is_main
                g.flag_auto_posts = not is_main
                # Yangi admin bo'lganda: "o'chir" huquqi bo'lsa sweep yoqiladi.
                # Keyingi huquq o'zgarishlari panel sozlamasini bosmaydi.
                was_admin = event.old_chat_member.status in {"administrator", "creator"}
                can_del = bool(
                    event.new_chat_member.status == "creator"
                    or getattr(event.new_chat_member, "can_delete_messages", False)
                )
                if not was_admin:
                    g.flag_delete_original = can_del and not is_main
            elif is_admin and is_ch:
                # Kanal: haydovchi e'loni + reklama; relay yo'q
                g.flag_relay_source = False
                g.flag_driver_posts = True
                g.flag_auto_posts = True
                g.flag_delete_original = False
            # #region agent log
            try:
                from bot.debug_agent import agent_log

                agent_log(
                    "H6",
                    "group.py:on_bot_chat_member",
                    "flags_after_admin",
                    {
                        "chat_id": event.chat.id,
                        "chat_type": chat_type,
                        "is_admin": is_admin,
                        "is_main": is_main,
                        "ads": g.flag_bot_ads,
                        "relay": g.flag_relay_source,
                        "driver": g.flag_driver_posts,
                        "auto": g.flag_auto_posts,
                    },
                )
            except Exception:
                pass
            # #endregion
            await refresh_group_meta(event.bot, session, event.chat.id)
            await session.commit()
            # Qayta qo'shilganda e'lon targetidan chiqarilgan bo'lsa — qaytarish
            if is_admin:
                try:
                    from bot.services.driver_raw_post import clear_unreachable_chat

                    clear_unreachable_chat(event.chat.id)
                except Exception:
                    pass
    except Exception:
        logger.exception("Yangi %s DB ga yozilmadi", kind)

    from bot.keyboards.inline_kb import admin_group_approve_kb

    await notify_admins(
        event.bot,
        f"Yangi {kind}: <b>{title}</b>. Yoqasizmi?\n"
        f"ID: <code>{event.chat.id}</code>\n"
        f"{'✅ Sozlamada bor' if known else '⚠️ Hali ro‘yxatda yo‘q'}\n"
        f"📣 Reklama + guruh flaglari: yoqilgan",
        reply_markup=admin_group_approve_kb(event.chat.id),
    )


@router.chat_member()
async def on_chat_member(event: ChatMemberUpdated) -> None:
    """Admin o'zgarsa sweep keshini yangilaydi (barcha guruhlarda)."""
    if event.chat.type not in {"group", "supergroup"}:
        return
    from bot.relay.admins import admin_cache

    user = event.new_chat_member.user
    if user is None:
        return
    admin_cache.apply_status(event.chat.id, user.id, event.new_chat_member.status)


async def _send_card(
    bot: Bot,
    chat_id: int,
    order: Order,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> Message | None:
    try:
        if order.photo_file_id:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=order.photo_file_id,
                caption=text,
                reply_markup=reply_markup,
            )
        return await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        logger.exception("Guruhga yuborilmadi %s / #%s", chat_id, order.id)
        return None


async def publish_order_to_group(bot: Bot, session: AsyncSession, order: Order) -> bool:
    from bot.debug_agent import agent_log

    text = order.to_group_text()
    markup = claim_kb(order.id)
    targets = _order_group_ids()
    # #region agent log
    agent_log(
        "H5",
        "group.py:publish_order_to_group",
        "targets",
        {
            "order_id": order.id,
            "targets": targets,
            "has_claim_kb": bool(markup and markup.inline_keyboard),
        },
    )
    # #endregion
    posts: dict[int, int] = {}
    errors: list[str] = []
    for chat_id in targets:
        msg = await _send_card(bot, chat_id, order, text, markup)
        if msg is not None:
            posts[chat_id] = msg.message_id
            # #region agent log
            agent_log(
                "H5",
                "group.py:publish_order_to_group",
                "posted",
                {
                    "order_id": order.id,
                    "chat_id": chat_id,
                    "message_id": msg.message_id,
                    "returned_markup": bool(msg.reply_markup),
                },
            )
            # #endregion
        else:
            errors.append(str(chat_id))
    if posts:
        order.set_posts_map(posts)
        await set_group_posts(session, order.id, posts)
        await session.commit()
    if errors:
        await notify_admins(
            bot,
            f"⚠️ Buyurtma #{order.id} ba'zi guruhlarga yuborilmadi:\n"
            + "\n".join(f"<code>{item}</code>" for item in errors),
        )
    return bool(posts)


async def edit_group_card(
    bot: Bot,
    order: Order,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    posts = order.posts_map()
    if not posts:
        return
    updated: dict[int, int] = dict(posts)
    for chat_id, message_id in posts.items():
        try:
            if order.photo_file_id:
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=text,
                    reply_markup=reply_markup,
                )
            else:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    reply_markup=reply_markup,
                )
        except TelegramBadRequest as exc:
            logger.warning("Tahrir bo'lmadi %s / #%s: %s", chat_id, order.id, exc)
            msg = await _send_card(bot, chat_id, order, text, reply_markup)
            if msg is not None:
                updated[chat_id] = msg.message_id
    order.set_posts_map(updated)


def _claim_block_reason(result: str) -> str:
    if result == "not_found":
        return "Buyurtma topilmadi. Eski havola yoki o'chirilgan buyurtma."
    if result == "cooldown":
        return (
            "Siz bu buyurtmani avval o'z vaqtida tasdiqlamagansiz yoki bekor qilgansiz. "
            "Boshqa haydovchilar olishi mumkin."
        )
    if result == "taken":
        return "Kechirasiz, ushbu buyurtmani boshqa haydovchi oldi."
    return "Xatolik. Qayta urinib ko'ring."


def _order_contact_kwargs(order: Order, *, include_passenger_link: bool = True) -> dict:
    passenger = order.passenger
    return {
        "phone": order.phone,
        "passenger_id": (
            passenger.telegram_id if include_passenger_link and passenger else None
        ),
        "passenger_username": (
            passenger.username if include_passenger_link and passenger else None
        ),
    }


def _privacy_blocked(exc: BaseException) -> bool:
    text = str(exc).upper()
    return "BUTTON_USER" in text or "USER_PRIVACY" in text


async def _send_preview_card(
    bot: Bot,
    order: Order,
    user: User,
    *,
    trace_id: str,
) -> None:
    """Preview kartani yuboradi. Privacy tugmasi xatosida havolasiz qayta urinadi."""
    from bot.services.claim_guard import claim_log

    text = order.to_driver_preview_text(order.passenger)
    kb = preview_kb(order.id, **_order_contact_kwargs(order))

    async def _send(markup: InlineKeyboardMarkup) -> None:
        if order.photo_file_id:
            await bot.send_photo(
                chat_id=user.id,
                photo=order.photo_file_id,
                caption=text[:1024],
                reply_markup=markup,
            )
        else:
            await bot.send_message(chat_id=user.id, text=text, reply_markup=markup)

    try:
        await _send(kb)
    except TelegramBadRequest as exc:
        if not _privacy_blocked(exc):
            raise
        claim_log(
            trace_id,
            "preview_privacy_fallback",
            order_id=order.id,
            user_id=user.id,
            error=type(exc).__name__,
        )
        await _send(preview_kb(order.id, **_order_contact_kwargs(order, include_passenger_link=False)))
    claim_log(trace_id, "preview_sent", order_id=order.id, user_id=user.id, telegram="ok")


async def show_order_preview(
    bot: Bot,
    session: AsyncSession,
    *,
    order_id: int,
    user: User,
    telegram_update_id: int | None = None,
    trace_id: str | None = None,
) -> str:
    """Guruhdagi «Buyurtmani olish»: lichkada shu buyurtmani ko'rsatadi, hali band qilmaydi."""
    import time

    from bot.services.claim_guard import claim_log, new_trace_id

    trace_id = trace_id or new_trace_id()
    started = time.perf_counter()
    claim_log(
        trace_id,
        "preview_start",
        update_id=telegram_update_id,
        user_id=user.id,
        order_id=order_id,
    )
    order = await get_order(session, order_id, with_relations=True)
    claim_log(
        trace_id,
        "db_order",
        order_id=order_id,
        user_id=user.id,
        found=order is not None,
        status=getattr(order, "status", None),
        driver_id=getattr(order, "driver_id", None),
    )
    if order is None:
        return _claim_block_reason("not_found")
    if user.id in order.rejected_id_list():
        return _claim_block_reason("cooldown")

    await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=user.id,
        action=ORDER_EVENT_VIEW,
        telegram_update_id=telegram_update_id,
    )
    await session.commit()

    if order.status == OrderStatus.CANCELLED.value:
        return f"#{order.id} buyurtma bekor qilingan."
    if order.status in {OrderStatus.ACCEPTED.value, OrderStatus.CONFIRMED.value}:
        if order.driver_id == user.id:
            await _send_taken_card(bot, session, order, user, trace_id=trace_id)
            return ""
        return _claim_block_reason("taken")
    if order.status != OrderStatus.PENDING.value:
        return f"#{order.id} buyurtma hozir olinmaydi. Holat: {order.status_display()}."

    try:
        await _send_preview_card(bot, order, user, trace_id=trace_id)
    except TelegramForbiddenError:
        claim_log(
            trace_id,
            "forbidden_dm",
            order_id=order.id,
            user_id=user.id,
            error="TelegramForbiddenError",
        )
        return "Bot sizga lichka yozolmayapti. /start bosing va qayta urinib ko'ring."
    except TelegramBadRequest:
        logger.exception("preview send failed order=%s", order.id)
        return "Buyurtma ma'lumotini yuborib bo'lmadi. Qayta urinib ko'ring."
    claim_log(
        trace_id,
        "preview_done",
        order_id=order.id,
        user_id=user.id,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )
    return ""


async def _send_taken_card(
    bot: Bot,
    session: AsyncSession,
    order: Order,
    user: User,
    *,
    trace_id: str | None = None,
) -> None:
    del session
    from bot.services.claim_guard import claim_log, new_trace_id

    trace_id = trace_id or new_trace_id()
    passenger = order.passenger
    taken = order.status == OrderStatus.CONFIRMED.value
    text = order.to_driver_private_text(passenger)
    kb = deal_kb(order.id, taken=taken, **_order_contact_kwargs(order))
    try:
        await bot.send_message(chat_id=user.id, text=text, reply_markup=kb)
    except TelegramBadRequest as exc:
        if not _privacy_blocked(exc):
            raise
        claim_log(
            trace_id,
            "taken_privacy_fallback",
            order_id=order.id,
            user_id=user.id,
            error=type(exc).__name__,
        )
        kb = deal_kb(
            order.id,
            taken=taken,
            **_order_contact_kwargs(order, include_passenger_link=False),
        )
        await bot.send_message(chat_id=user.id, text=text, reply_markup=kb)
    claim_log(trace_id, "taken_sent", order_id=order.id, user_id=user.id, telegram="ok")


async def complete_take(
    bot: Bot,
    session: AsyncSession,
    *,
    order_id: int,
    user: User,
    telegram_update_id: int | None = None,
) -> tuple[str, Order | None]:
    """«Ha, oldim»: atomik biriktirish. (xabar, order)."""
    await record_order_driver_event(
        session,
        order_id=order_id,
        user_id=user.id,
        action=ORDER_EVENT_ATTEMPT,
        telegram_update_id=telegram_update_id,
    )
    result, order = await take_order(session, order_id, user.id)
    if result not in {"ok", "already"} or order is None:
        await session.commit()
        return _claim_block_reason(result), order

    first_success = result == "ok"
    if first_success:
        await record_order_driver_event(
            session,
            order_id=order.id,
            user_id=user.id,
            action=ORDER_EVENT_SUCCESS,
            telegram_update_id=telegram_update_id,
        )
        await session.commit()

    driver = await get_driver(session, user.id)
    driver_name = (
        driver.full_name if driver and driver.full_name else (user.full_name or "Haydovchi")
    )
    if first_success:
        await edit_group_card(bot, order, order.to_confirmed_group_text(driver_name))
        await set_group_posts(session, order.id, order.posts_map())
        await session.commit()
        passenger = order.passenger
        if passenger:
            try:
                from html import escape

                safe_driver = escape(driver_name, quote=False)
                await bot.send_message(
                    passenger.telegram_id,
                    f"🚘 Haydovchi <b>{safe_driver}</b> buyurtmangizni (#{order.id}) oldi.\n"
                    "Tez orada siz bilan bog'lanadi.",
                )
            except TelegramForbiddenError:
                logger.info("Mijoz %s botni bloklagan", passenger.telegram_id)
    if result == "already":
        return "already", order
    return f"✅ #{order.id} buyurtma sizga biriktirildi.", order


async def process_claim(
    bot: Bot,
    session: AsyncSession,
    *,
    order_id: int,
    user: User,
    telegram_update_id: int | None = None,
) -> str:
    """
    Eski guruh callbacklari: lichkaga preview yuboradi.
    Band qilish faqat «Ha, oldim» da.
    """
    preview = await show_order_preview(
        bot,
        session,
        order_id=order_id,
        user=user,
        telegram_update_id=telegram_update_id,
    )
    if preview:
        return preview
    return "Buyurtma lichkangizda ochildi. Mos kelsa «Ha, oldim» ni bosing."


@router.message(Command("top", "reyting", "leaderboard"))
async def cmd_group_top(message: Message, session: AsyncSession) -> None:
    """Guruhda kim peshqadamligini bilish: /top, /top hafta, /top oy."""
    from bot.services.leaderboard import get_leaderboard_text_by_type

    parts = (message.text or "").split()[1:]
    p_type = "daily"
    if parts:
        arg = parts[0].lower()
        if "hafta" in arg or "week" in arg:
            p_type = "weekly"
        elif "oy" in arg or "month" in arg:
            p_type = "monthly"

    text = await get_leaderboard_text_by_type(session, p_type)
    await message.answer(text, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("claim:"))
async def claim_order_cb(
    callback: CallbackQuery,
    session: AsyncSession,
    event_update: Update,
) -> None:
    """Eski callback tugmalar: lichkada preview, darhol band qilmaydi."""
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Noto'g'ri buyurtma.", show_alert=True)
        return

    text = await process_claim(
        callback.bot,
        session,
        order_id=order_id,
        user=user,
        telegram_update_id=event_update.update_id,
    )
    await callback.answer(text[:200], show_alert=True)
