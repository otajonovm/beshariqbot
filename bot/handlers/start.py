""" /start va deep-link. Boshqa FSM handlerlardan OLDIN ishlashi shart. """

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.db_requests import get_driver, upsert_user
from bot.database.models import DriverStatus
from bot.keyboards.default_kb import main_menu_kb
from bot.services.claim_guard import (
    claim_log,
    looks_like_claim_payload,
    new_trace_id,
    parse_claim_payload,
)

logger = logging.getLogger(__name__)
router = Router(name="start")
router.message.filter(F.chat.type == "private")


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    command: CommandObject,
    event_update=None,
) -> None:
    await state.clear()
    user = message.from_user
    if user is None:
        return

    payload = (command.args or "").strip()
    update_id = getattr(event_update, "update_id", None)
    trace_id = new_trace_id()
    claim_log(
        trace_id,
        "start_handler",
        update_id=update_id,
        user_id=user.id,
        payload=payload[:64] if payload else "",
    )

    try:
        await upsert_user(
            session,
            telegram_id=user.id,
            full_name=user.full_name,
            username=user.username,
        )
        await session.commit()
    except SQLAlchemyError:
        logger.exception("start upsert failed user=%s", user.id)
        await message.answer(
            "Baza vaqtincha ishlamayapti. Birozdan keyin /start ni qayta bosing.",
            reply_markup=main_menu_kb(),
        )
        return
    except Exception:
        logger.exception("start upsert failed user=%s", user.id)
        await message.answer(
            "Xatolik yuz berdi. Qayta /start bosing.",
            reply_markup=main_menu_kb(),
        )
        return

    # Guruhdagi "Buyurtmani olish" → t.me/bot?start=claim_123
    # Lichkada preview ochiladi. Buyurtma faqat «Ha, oldim» da biriktiriladi.
    if looks_like_claim_payload(payload):
        order_id = parse_claim_payload(payload)
        if order_id is None:
            await message.answer(
                "Noto'g'ri buyurtma havolasi.",
                reply_markup=main_menu_kb(),
            )
            return
        from bot.handlers.group import show_order_preview

        try:
            result_text = await show_order_preview(
                message.bot,
                session,
                order_id=order_id,
                user=user,
                telegram_update_id=update_id,
                trace_id=trace_id,
            )
        except SQLAlchemyError:
            logger.exception("claim preview db error order=%s user=%s", order_id, user.id)
            await message.answer(
                "Baza vaqtincha ishlamayapti. Buyurtmani birozdan keyin qayta oching.",
                reply_markup=main_menu_kb(),
            )
            return
        except Exception:
            logger.exception("claim preview failed order=%s user=%s", order_id, user.id)
            await message.answer(
                "Buyurtmani ochishda xatolik. Qayta urinib ko'ring.",
                reply_markup=main_menu_kb(),
            )
            return
        if result_text:
            await message.answer(result_text, reply_markup=main_menu_kb())
        return

    # Haydovchi e'lonidagi "Zakas berish" → t.me/bot?start=book_<driver_id>
    if payload.startswith("book_"):
        from bot.handlers.passenger import _handle_driver_book

        await _handle_driver_book(message, session, user, payload)
        return

    # Reklama deep link: t.me/bot?start=order
    if payload == "order" or payload.startswith("order"):
        from bot.services.bot_ads import record_ad_click

        try:
            await record_ad_click(session, user.id)
            await session.commit()
        except Exception:
            logger.exception("ad click yozilmadi user=%s", user.id)
        await state.update_data(order_source="ad")
        await message.answer(
            "🚕 <b>Taksi chaqirish</b>\n\nYo'nalishni tanlang:",
            reply_markup=main_menu_kb(),
        )
        return

    # Oddiy /start: buyurtma qidirilmaydi.
    try:
        driver = await get_driver(session, user.id)
    except SQLAlchemyError:
        logger.exception("start driver lookup failed user=%s", user.id)
        await message.answer(
            "Baza vaqtincha ishlamayapti. Birozdan keyin /start ni qayta bosing.",
            reply_markup=main_menu_kb(),
        )
        return

    if driver is not None and driver.is_legacy_or_approved() and driver.is_access_valid():
        from bot.handlers.driver import show_driver_panel

        await message.answer(
            "Assalomu alaykum!\n\n"
            "E'lon matnini shu yerga yozing yoki forward qiling — "
            "bot barcha guruhlarga yuboradi.\n"
            "Yoki «📢 E'lon berish» tugmasidan foydalaning."
        )
        await show_driver_panel(message, driver)
        return
    if driver is not None and (
        driver.is_soft_deleted() or driver.status == DriverStatus.BANNED.value
    ):
        await message.answer(
            "⛔ Haydovchi profilingiz yopiq.\n\nYo'lovchi sifatida buyurtma berishingiz mumkin:",
            reply_markup=main_menu_kb(),
        )
        return
    if driver is not None and driver.status == DriverStatus.PENDING.value:
        await message.answer(
            "Assalomu alaykum!\n\n"
            "⏳ Haydovchi arizangiz ko'rib chiqilmoqda.\n"
            "Tasdiqlangach panel avtomatik ochiladi.\n\n"
            "Hozircha yo'lovchi sifatida buyurtma berishingiz mumkin:",
            reply_markup=main_menu_kb(),
        )
        return

    await message.answer(
        "Assalomu alaykum!\n\n"
        "<b>Karvon Taxi: Beshariq — Toshkent</b>\n"
        "Faqat taksi va pochta xizmati.\n\n"
        "Yo'nalishni tanlang:",
        reply_markup=main_menu_kb(),
    )
