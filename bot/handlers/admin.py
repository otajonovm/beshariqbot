"""Admin: statistika, obunani uzaytirish va gemifikatsiya reytinglari."""

from __future__ import annotations

import logging
import re
from datetime import UTC

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, TelegramObject
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.database.db_requests import (
    approve_driver,
    block_driver,
    extend_subscription,
    get_driver,
    get_order_driver_event_stats,
    get_stats,
    list_drivers,
    reject_driver,
    unblock_driver,
)
from bot.database.models import DriverStatus
from bot.keyboards.default_kb import BTN_CANCEL, driver_panel_kb, main_menu_kb
from bot.keyboards.inline_kb import admin_flags_kb, admin_leaderboard_kb, admin_menu_kb
from bot.relay.detect import normalize
from bot.relay.service import groups_overview
from bot.relay.store import add_keyword, disable_keyword, format_relay_stats
from bot.services.feature_flags import (
    FLAG_BY_KEY,
    flags_status_lines,
    is_enabled,
    set_flag,
    snapshot,
)
from bot.services.leaderboard import get_leaderboard_text_by_type, publish_leaderboard_to_group
from bot.states.order_states import AdminExtend

logger = logging.getLogger(__name__)
router = Router(name="admin")


class IsAdmin(BaseFilter):
    async def __call__(self, event: TelegramObject) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user and settings.is_admin(user.id))


router.message.filter(F.chat.type == "private", IsAdmin())
router.callback_query.filter(F.message.chat.type == "private", IsAdmin())


def _fmt_dt(dt) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone().strftime("%d.%m.%Y %H:%M")


def _fmt_stats(stats, recent_drivers=None) -> str:
    text = (
        "📊 <b>Karvon Taxi statistikasi</b>\n\n"
        f"👥 Foydalanuvchilar: <b>{stats.users}</b>\n"
        f"🚘 Haydovchilar: <b>{stats.drivers_total}</b>\n"
        f"   • Aktiv: {stats.drivers_active}\n"
        f"   • Obunali: {stats.drivers_paid}\n"
        f"   • Tugagan: {stats.drivers_expired}\n\n"
        f"📋 Buyurtmalar: <b>{stats.orders_total}</b>\n"
        f"   • Kutilmoqda: {stats.orders_pending}\n"
        f"   • Qabul qilingan: {stats.orders_accepted}\n"
        f"   • Tasdiqlangan: {stats.orders_confirmed}\n"
        f"   🚖 Taksi: {stats.orders_taxi}\n"
        f"   📦 Pochta: {stats.orders_parcel}"
    )
    if recent_drivers:
        lines = ["\n\n🆕 <b>So'nggi taksi bo'lib qo'shilganlar</b>"]
        for d in recent_drivers[:10]:
            lines.append(
                f"• {_fmt_dt(d.created_at)} — <b>{d.full_name}</b>\n"
                f"  <code>{d.telegram_id}</code> · {d.car_model} {d.car_number}"
            )
        text += "\n".join(lines)
    return text


def _driver_line(driver) -> str:
    paid = "💳" if driver.has_paid_subscription() else "📌"
    status = driver.status
    until = ""
    if driver.subscription_until:
        until = f" · obuna: {_fmt_dt(driver.subscription_until)}"
    left = driver.subscription_days_left()
    left_s = f" · {left} kun qoldi" if left is not None else ""
    missing = driver.missing_field_labels()
    miss_s = (
        f"\n   ⚠️ Yetishmayapti: {', '.join(missing)}"
        if missing
        else "\n   ✅ Profil to'liq"
    )
    color = f" · {driver.car_color}" if getattr(driver, "car_color", None) else ""
    seats = (
        f" · {driver.seats_count} joy"
        if getattr(driver, "seats_count", None)
        else ""
    )
    dep = getattr(driver, "last_departure_text", None) or "—"
    route_key = getattr(driver, "preferred_direction", None)
    from bot.database.models import DIRECTION_LABELS

    if route_key and route_key in DIRECTION_LABELS:
        o, d = DIRECTION_LABELS[route_key]
        route = f"{o}➡️{d}"
    else:
        route = "—"
    return (
        f"{paid} <code>{driver.telegram_id}</code> {driver.full_name}\n"
        f"   {driver.car_model or '—'} {driver.car_number or '—'}{color}{seats} · {status}{until}{left_s}\n"
        f"   📞 {driver.phone or '—'} · 🕐 {dep}\n"
        f"   📍 {route}\n"
        f"   📅 Qo'shilgan: {_fmt_dt(driver.created_at)}"
        f"{miss_s}"
    )


@router.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🔐 Admin panel:", reply_markup=admin_menu_kb())


async def _relay_stats(session: AsyncSession) -> str:
    try:
        return await format_relay_stats(session)
    except Exception:
        logger.exception("relay stats")
        return "🚕 <b>Yo'naltirish (bugun)</b>\nStatistika hozircha o'qilmadi."


@router.message(Command("stats"))
async def cmd_stats(message: Message, session: AsyncSession) -> None:
    await message.answer(await _relay_stats(session))
    stats = await get_stats(session)
    recent = await list_drivers(session, limit=10)
    claim = await get_order_driver_event_stats(session, days=1)
    await message.answer(
        _fmt_stats(stats, recent)
        + "\n\n"
        + "Haydovchi buyurtma voronkasi (bugun):\n"
        + f"👁 Ko'rish: <b>{claim['views']}</b>\n"
        + f"🟢 Urinish: <b>{claim['attempts']}</b>\n"
        + f"✅ Olish: <b>{claim['successes']}</b>"
    )


@router.message(Command("top", "reyting", "leaderboard"))
async def cmd_admin_top(message: Message, session: AsyncSession) -> None:
    """/top, /top hafta, /top oy orqali reytingni ko'rish."""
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


@router.message(Command("drivers"))
async def cmd_drivers(message: Message, session: AsyncSession) -> None:
    drivers = await list_drivers(session)
    if not drivers:
        await message.answer("Haydovchilar yo'q.")
        return
    chunks: list[str] = []
    buf = "🚘 <b>Haydovchilar</b>\n"
    for d in drivers:
        line = "\n" + _driver_line(d)
        if len(buf) + len(line) > 3900:
            chunks.append(buf)
            buf = line.lstrip()
        else:
            buf += line
    chunks.append(buf)
    for chunk in chunks:
        await message.answer(chunk)


@router.message(Command("block"))
async def cmd_block(message: Message, session: AsyncSession) -> None:
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Format: <code>/block 123456789</code>")
        return
    driver_id = int(parts[1])
    driver = await block_driver(session, driver_id)
    await session.commit()
    if driver is None:
        await message.answer("Haydovchi topilmadi.")
        return
    await message.answer(f"🚫 Bloklandi: {driver.full_name} (<code>{driver_id}</code>)")
    try:
        await message.bot.send_message(
            driver_id,
            "⛔ Profilingiz admin tomonidan bloklandi. Savol bo'lsa admin bilan bog'laning.",
            reply_markup=main_menu_kb(),
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        pass


@router.message(Command("unblock"))
async def cmd_unblock(message: Message, session: AsyncSession) -> None:
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Format: <code>/unblock 123456789</code>")
        return
    driver_id = int(parts[1])
    driver = await unblock_driver(session, driver_id)
    await session.commit()
    if driver is None:
        await message.answer("Haydovchi topilmadi.")
        return
    await message.answer(f"✅ Blokdan chiqarildi: {driver.full_name} (<code>{driver_id}</code>)")
    try:
        await message.bot.send_message(
            driver_id,
            "✅ Profilingiz qayta faollashtirildi.",
            reply_markup=driver_panel_kb(),
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        pass


@router.callback_query(F.data.startswith("drv_approve:"))
async def cb_approve_driver(callback: CallbackQuery, session: AsyncSession) -> None:
    if not callback.data:
        await callback.answer()
        return
    try:
        driver_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Noto'g'ri so'rov.", show_alert=True)
        return
    driver = await approve_driver(session, driver_id)
    await session.commit()
    if driver is None:
        await callback.answer("Haydovchi topilmadi.", show_alert=True)
        return
    if driver.status == DriverStatus.BANNED.value:
        await callback.answer("Bloklangan — avval /unblock.", show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer(
        f"✅ Tasdiqlandi: {driver.full_name} (<code>{driver_id}</code>)"
    )
    try:
        await callback.bot.send_message(
            driver_id,
            "🎉 Arizangiz tasdiqlandi! Haydovchi paneli ochildi.",
            reply_markup=driver_panel_kb(),
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        await callback.message.answer("Haydovchiga yozib bo'lmadi.")
    # Barcha adminlarga xabar (kim tasdiqlaganini bilishsin)
    from bot.services.notify import notify_admins

    who = callback.from_user.full_name if callback.from_user else "Admin"
    await notify_admins(
        callback.bot,
        f"✅ {who} tasdiqladi: <b>{driver.full_name}</b> (<code>{driver_id}</code>)",
    )
    await callback.answer("Tasdiqlandi.")


@router.callback_query(F.data.startswith("drv_reject:"))
async def cb_reject_driver(callback: CallbackQuery, session: AsyncSession) -> None:
    if not callback.data:
        await callback.answer()
        return
    try:
        driver_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Noto'g'ri so'rov.", show_alert=True)
        return
    driver = await reject_driver(session, driver_id)
    await session.commit()
    if driver is None:
        await callback.answer("Haydovchi topilmadi.", show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer(
        f"❌ Rad etildi: {driver.full_name} (<code>{driver_id}</code>)"
    )
    try:
        await callback.bot.send_message(
            driver_id,
            "Arizangiz rad etildi. Savol bo'lsa admin bilan bog'laning.",
            reply_markup=main_menu_kb(),
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        pass
    from bot.services.notify import notify_admins

    who = callback.from_user.full_name if callback.from_user else "Admin"
    await notify_admins(
        callback.bot,
        f"❌ {who} rad etdi: <b>{driver.full_name}</b> (<code>{driver_id}</code>)",
    )
    await callback.answer("Rad etildi.")


@router.message(Command("extend"))
async def cmd_extend(message: Message, session: AsyncSession) -> None:
    """
    /extend <telegram_id> <kun>
    Masalan: /extend 123456789 30
    """
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Format: <code>/extend 123456789 30</code>")
        return
    await _do_extend(message, session, int(parts[1]), int(parts[2]))


async def _groups_status_text(bot) -> str:
    me = await bot.get_me()
    lines = ["👥 <b>Guruhlar holati</b>\n"]
    for chat_id in settings.group_ids:
        try:
            chat = await bot.get_chat(chat_id)
            member = await bot.get_chat_member(chat_id, me.id)
            status = member.status
            star = "⭐ Asosiy · " if chat_id == settings.primary_group_id else ""
            if status == "administrator":
                can_post = getattr(member, "can_post_messages", True)
                extra = "xabar yozishi mumkin" if can_post is not False else "xabar yozish huquqi yo'q"
                lines.append(
                    f"✅ {star}<b>{chat.title}</b>\n"
                    f"   ID: <code>{chat_id}</code>\n"
                    f"   Holat: admin · {extra}"
                )
            elif status == "member":
                lines.append(
                    f"⚠️ {star}<b>{chat.title}</b>\n"
                    f"   ID: <code>{chat_id}</code>\n"
                    f"   Holat: a'zo, lekin admin emas"
                )
            elif status in {"left", "kicked"}:
                lines.append(
                    f"❌ ID: <code>{chat_id}</code>\n"
                    f"   Holat: guruhda yo'q ({status})"
                )
            else:
                lines.append(
                    f"⚠️ <b>{chat.title}</b>\n"
                    f"   ID: <code>{chat_id}</code>\n"
                    f"   Holat: {status}"
                )
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            lines.append(
                f"❌ ID: <code>{chat_id}</code>\n"
                f"   Ulanmagan yoki bot admin emas.\n"
                f"   <code>{exc}</code>"
            )
    lines.append(
        "\nTekshirish: guruhda botni admin qiling, keyin yana /groups yuboring."
    )
    return "\n\n".join(lines) + "\n\n" + groups_overview()


@router.message(Command("groups"))
async def cmd_groups(message: Message) -> None:
    await message.answer(await _groups_status_text(message.bot))


@router.callback_query(F.data == "admin:groups")
async def cb_groups(callback: CallbackQuery, session: AsyncSession) -> None:
    from bot.keyboards.inline_kb import admin_groups_list_kb
    from bot.services.bot_groups import list_groups

    groups = await list_groups(session)
    try:
        await callback.message.edit_text(
            "👥 <b>Guruhlar</b>",
            reply_markup=admin_groups_list_kb(groups),
        )
    except TelegramBadRequest:
        await callback.message.answer(
            "👥 <b>Guruhlar</b>",
            reply_markup=admin_groups_list_kb(groups),
        )
    await callback.answer()


_WORD_KINDS = {
    "passenger": "passenger",
    "yolovchi": "passenger",
    "p": "passenger",
    "driver": "driver",
    "haydovchi": "driver",
    "h": "driver",
    "d": "driver",
}


def _parse_kind(token: str) -> str | None:
    return _WORD_KINDS.get(normalize(token))


@router.message(Command("addword"))
async def cmd_addword(message: Message, session: AsyncSession) -> None:
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or _parse_kind(parts[1]) is None:
        await message.answer(
            "Format:\n"
            "<code>/addword yolovchi taksi shart</code>\n"
            "<code>/addword haydovchi bosh joy</code>"
        )
        return
    kind = _parse_kind(parts[1]) or "passenger"
    ok, phrase = await add_keyword(session, kind, parts[2])
    if not ok:
        await message.answer(phrase)
        return
    label = "yo'lovchi" if kind == "passenger" else "haydovchi"
    await message.answer(f"✅ Qo'shildi ({label}): <code>{phrase}</code>")


@router.message(Command("delword"))
async def cmd_delword(message: Message, session: AsyncSession) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Format: <code>/delword joy bor</code>")
        return
    ok, phrase = await disable_keyword(session, parts[1])
    if not ok:
        await message.answer(f"Topilmadi: <code>{phrase}</code>")
        return
    await message.answer(f"🗑 O'chirildi: <code>{phrase}</code>")


@router.callback_query(F.data == "admin:lb_menu")
async def cb_lb_menu(callback: CallbackQuery) -> None:
    try:
        await callback.message.edit_text(
            "🏆 <b>Reyting va Statistika (Gemifikatsiya)</b>\n\n"
            "Kerakli davrni tanlang yoki natijalarni hoziroq guruhga e'lon qiling:",
            reply_markup=admin_leaderboard_kb(),
        )
    except TelegramBadRequest:
        await callback.message.answer(
            "🏆 <b>Reyting va Statistika (Gemifikatsiya)</b>\n\n"
            "Kerakli davrni tanlang yoki natijalarni hoziroq guruhga e'lon qiling:",
            reply_markup=admin_leaderboard_kb(),
        )
    await callback.answer()


@router.callback_query(F.data == "admin:back_main")
async def cb_back_main(callback: CallbackQuery) -> None:
    try:
        await callback.message.edit_text("🔐 Admin panel:", reply_markup=admin_menu_kb())
    except TelegramBadRequest:
        await callback.message.answer("🔐 Admin panel:", reply_markup=admin_menu_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:flags")
async def cb_flags(callback: CallbackQuery) -> None:
    from bot.keyboards.inline_kb import admin_nav_row
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.services.feature_flags import FLAG_DEFS, snapshot as snap

    vals = snap()
    rows: list[list[InlineKeyboardButton]] = []
    for meta in FLAG_DEFS:
        mark = "✅" if vals.get(meta.key, True) else "❌"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark} {meta.title}",
                    callback_data=f"admin:flag:{meta.key}",
                )
            ]
        )
    rows.append(admin_nav_row(back="adm:prem:menu"))
    text = flags_status_lines()
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("admin:flag:"))
async def cb_flag_toggle(callback: CallbackQuery, session: AsyncSession) -> None:
    if not callback.data:
        await callback.answer()
        return
    key = callback.data.split(":", 2)[2]
    meta = FLAG_BY_KEY.get(key)
    if meta is None:
        await callback.answer("Noma'lum flag.", show_alert=True)
        return
    new_val = not is_enabled(key)
    await set_flag(session, key, new_val)
    await session.commit()

    # Avto-e'lon o'chirilsa faol sessiyalarni to'xtat
    if key == "driver_auto_post" and not new_val:
        from sqlalchemy import select

        from bot.database.db_requests import stop_auto_post
        from bot.database.models import AutoPostSession, AutoPostStatus

        result = await session.execute(
            select(AutoPostSession.driver_id).where(
                AutoPostSession.status == AutoPostStatus.ACTIVE.value
            )
        )
        for driver_id in result.scalars().all():
            await stop_auto_post(session, int(driver_id), reason="manual")
        await session.commit()

    # Premium menyuga qaytish yoki flags
    from bot.keyboards.inline_kb import admin_premium_global_kb

    if meta.premium:
        text = (
            "⭐ <b>Premium</b>\n\n"
            "Global o'chiq bo'lsa — hech kimda ishlamaydi."
        )
        try:
            await callback.message.edit_text(text, reply_markup=admin_premium_global_kb())
        except TelegramBadRequest:
            await callback.message.answer(text, reply_markup=admin_premium_global_kb())
    else:
        await cb_flags(callback)
        return
    state = "yoqildi" if new_val else "o'chirildi"
    await callback.answer(f"{meta.title}: {state}")


@router.callback_query(F.data.startswith("admin:lb:"))
async def cb_lb_view(callback: CallbackQuery, session: AsyncSession) -> None:
    p_type = callback.data.split(":", 2)[2]
    text = await get_leaderboard_text_by_type(session, p_type)
    await callback.message.answer(text, disable_web_page_preview=True)
    await callback.answer()


@router.callback_query(F.data.startswith("admin:lb_post:"))
async def cb_lb_post(callback: CallbackQuery, session: AsyncSession) -> None:
    p_type = callback.data.split(":", 2)[2]
    text = await get_leaderboard_text_by_type(session, p_type)
    ok = await publish_leaderboard_to_group(callback.bot, text)
    if ok:
        await callback.answer("✅ Reyting muvaffaqiyatli guruhga e'lon qilindi!", show_alert=True)
    else:
        await callback.answer("❌ Guruhga e'lon qilib bo'lmadi (bot adminligini tekshiring).", show_alert=True)


@router.callback_query(F.data == "admin:drivers")
async def cb_drivers(callback: CallbackQuery, session: AsyncSession) -> None:
    from bot.database.db_requests import search_drivers
    from bot.keyboards.inline_kb import admin_drivers_list_kb

    rows, total = await search_drivers(session, None, offset=0, limit=10)
    try:
        await callback.message.edit_text(
            f"🚖 <b>Haydovchilar</b> ({total} ta)",
            reply_markup=admin_drivers_list_kb(rows, page=0, total=total),
        )
    except TelegramBadRequest:
        await callback.message.answer(
            f"🚖 <b>Haydovchilar</b> ({total} ta)",
            reply_markup=admin_drivers_list_kb(rows, page=0, total=total),
        )
    await callback.answer()


@router.callback_query(F.data == "admin:extend")
async def cb_extend_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminExtend.driver_id)
    await callback.message.answer(
        "Haydovchining Telegram ID sini yuboring.\n"
        "Yoki: <code>/extend 123456789 30</code>"
    )
    await callback.answer()


@router.message(AdminExtend.driver_id, F.text)
async def admin_extend_id(message: Message, state: FSMContext) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    text = (message.text or "").strip()
    if not re.fullmatch(r"\d{5,15}", text):
        await message.answer("Faqat raqamli Telegram ID yuboring.")
        return
    await state.update_data(driver_id=int(text))
    await state.set_state(AdminExtend.days)
    await message.answer("Necha kunga uzaytirilsin? (masalan: 30)")


@router.message(AdminExtend.days, F.text)
async def admin_extend_days(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    text = (message.text or "").strip()
    if not text.isdigit() or not (1 <= int(text) <= 366):
        await message.answer("1–366 orasidagi kunni yozing.")
        return
    data = await state.get_data()
    await state.clear()
    await _do_extend(message, session, int(data["driver_id"]), int(text))


async def _do_extend(message: Message, session: AsyncSession, driver_id: int, days: int) -> None:
    if days < 1 or days > 366:
        await message.answer("Kun 1–366 oralig'ida bo'lsin.")
        return
    was_expired = False
    existing = await get_driver(session, driver_id)
    if existing is None:
        await message.answer("Bunday haydovchi topilmadi.")
        return
    was_expired = existing.status == DriverStatus.EXPIRED.value or existing.kicked_at is not None

    driver = await extend_subscription(session, driver_id, days)
    if driver is None:
        await message.answer("Bunday haydovchi topilmadi.")
        return

    invite_links: list[str] = []
    if was_expired:
        from bot.handlers.group import create_driver_invite_links

        for chat_id in settings.group_ids:
            try:
                await message.bot.unban_chat_member(
                    chat_id=chat_id,
                    user_id=driver_id,
                    only_if_banned=True,
                )
            except (TelegramBadRequest, TelegramForbiddenError) as exc:
                logger.warning("Unban ishlamadi %s / %s: %s", driver_id, chat_id, exc)
        invite_links = await create_driver_invite_links(message.bot)

    until = driver.subscription_until
    if until and until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    until_s = until.astimezone().strftime("%d.%m.%Y %H:%M") if until else "—"

    await message.answer(
        f"✅ Obuna uzaytirildi.\n"
        f"Haydovchi: {driver.full_name} (<code>{driver_id}</code>)\n"
        f"Muddat: <b>{until_s}</b> ({days} kun)"
    )
    try:
        text = (
            f"✅ Oylik obunangiz {days} kunga uzaytirildi.\n"
            f"Amal qilish muddati: <b>{until_s}</b>"
        )
        if invite_links:
            text += (
                f"\n\n⭐ Asosiy guruh ({settings.primary_group_title}):\n"
                f"{settings.primary_group_invite}"
            )
        await message.bot.send_message(driver_id, text)
    except TelegramForbiddenError:
        await message.answer("Haydovchiga lichka yozib bo'lmadi (botni bloklagan).")
