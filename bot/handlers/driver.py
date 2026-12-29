"""Haydovchi profili, panel, e'lon, kelishuv va bekor qilish."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, Update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.database.db_requests import (
    cancel_deal_and_reopen,
    confirm_deal,
    get_driver,
    get_order,
    record_order_driver_event,
    submit_driver_application,
    update_driver_fields,
)
from bot.database.models import (
    CANCEL_REASON_LABELS,
    DIRECTION_LABELS,
    DRIVER_FIELD_LABELS,
    ORDER_EVENT_SUCCESS,
    Driver,
    DriverStatus,
    OrderStatus,
)
from bot.handlers.group import create_driver_invite_links, edit_group_card
from bot.keyboards.default_kb import (
    ANN_KIND_BY_BTN,
    BTN_ABORT,
    BTN_ANNOUNCE,
    BTN_BACK,
    BTN_BT,
    BTN_CANCEL,
    BTN_DELETE_PHOTO,
    BTN_DRIVER_GROUPS,
    BTN_PASSENGER_MENU,
    BTN_PROFILE,
    BTN_REPEAT_LAST,
    BTN_SKIP,
    BTN_TB,
    DIRECTION_BY_BTN,
    DRIVER_START_BUTTONS,
    RESERVED_PRIVATE_TEXTS,
    announce_direction_kb,
    announce_kind_kb,
    announce_seats_kb,
    cancel_kb,
    contact_kb,
    driver_name_kb,
    driver_panel_kb,
    driver_seats_kb,
    main_menu_kb,
    profile_edit_nav_kb,
    profile_photo_kb,
    skip_kb,
)
from bot.keyboards.inline_kb import (
    cancel_reason_kb,
    claim_kb,
    deal_kb,
    departure_time_kb,
    driver_approval_kb,
    group_invite_kb,
    profile_edit_kb,
    profile_ready_kb,
    profile_route_kb,
    profile_seats_kb,
    raw_post_confirm_kb,
    rejected_resubmit_kb,
)
from bot.services.auto_post import payload_to_dict
from bot.services.departure import (
    normalize_departure,
    resolve_template,
    strip_departure_line,
)
from bot.services.driver_raw_post import (
    RawPayload,
    check_post_limit,
    compose_body,
    format_result,
    get_last_raw,
    post_to_main,
    post_to_rest,
    record_post,
    save_last_raw,
)


async def _persist_last_announce(driver_id: int, payload: RawPayload) -> None:
    """Xotira + DB (restart uchun)."""
    from bot.database.db_requests import save_driver_last_announce
    from bot.database.models import async_session_maker

    save_last_raw(driver_id, payload)
    try:
        async with async_session_maker() as session:
            await save_driver_last_announce(
                session, driver_id, payload_to_dict(payload)
            )
            await session.commit()
    except Exception:
        logger.debug("persist last_announce fail", exc_info=True)
from bot.services.notify import notify_admins
from bot.states.order_states import (
    DriverAnnounce,
    DriverMissing,
    DriverProfileEdit,
    DriverRawPost,
    DriverReg,
)

PROFILE_FIELD_PROMPTS: dict[str, str] = {
    "name": "Yangi ismingizni yozing:",
    "phone": "Telefon raqamingizni yuboring (tugma yoki +998...):",
    "car": "Mashina rusumini yozing (masalan: Cobalt):",
    "color": "Mashina rangini yozing:",
    "plate": "Davlat raqamini yozing (masalan: 40 A 123 BA):",
}

logger = logging.getLogger(__name__)
router = Router(name="driver")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")

CAR_NUMBER_RE = re.compile(r"^[A-Za-z0-9\-\s]{5,15}$")
PHONE_RE = re.compile(r"^\+?\d{9,15}$")

MISSING_PROMPTS: dict[str, str] = {
    "phone": "📞 Telefon raqamingizni yuboring:",
    "car_model": "Mashina rusumingizni yozing (masalan: <i>Cobalt</i>):",
    "car_number": "Mashina raqamingizni yozing (masalan: <i>40 A 123 BA</i>):",
    "car_color": "Mashina rangini yozing yoki o'tkazib yuboring:",
    "seats_count": "O'rinlar sonini yozing (1–8) yoki o'tkazib yuboring:",
    "photo_file_id": "Mashina rasmini yuboring yoki o'tkazib yuboring:",
}


def _fmt_until(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    local = dt.astimezone()
    return local.strftime("%d.%m.%Y %H:%M")


def _normalize_phone(raw: str) -> str | None:
    cleaned = re.sub(r"[\s\-()]", "", raw.strip())
    if not PHONE_RE.match(cleaned):
        return None
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    elif cleaned.startswith("9") and len(cleaned) == 9:
        cleaned = "+998" + cleaned
    elif cleaned.startswith("998") and not cleaned.startswith("+") or not cleaned.startswith("+"):
        cleaned = "+" + cleaned
    return cleaned


def _normalize_plate(raw: str) -> str | None:
    number = re.sub(r"\s+", " ", raw.strip()).upper()
    if not CAR_NUMBER_RE.match(number):
        return None
    return number


def _panel_kb(
    driver: Driver | int | None = None,
    *,
    auto_active: bool | None = None,
) -> ReplyKeyboardMarkup:
    from bot.services.feature_flags import driver_feature_enabled

    drv_obj: Driver | None = driver if isinstance(driver, Driver) else None
    if isinstance(driver, Driver):
        uid = driver.telegram_id
        from bot.services.auto_post import hydrate_last_raw

        hydrate_last_raw(driver)
    elif isinstance(driver, int):
        uid = driver
    else:
        uid = None
    show_raw = driver_feature_enabled("driver_raw_post", drv_obj)
    show_auto = driver_feature_enabled("driver_auto_post", drv_obj)
    has_last = bool(uid and show_raw and get_last_raw(uid))
    if auto_active is None and uid is not None and show_auto:
        from bot.services.auto_post import is_auto_active

        auto_active = is_auto_active(uid)
    elif not show_auto:
        auto_active = False
    return driver_panel_kb(
        has_last=has_last,
        auto_active=bool(auto_active),
        show_wizard=driver_feature_enabled("driver_wizard", drv_obj),
        show_raw=show_raw,
        show_auto=show_auto,
        show_profile=driver_feature_enabled("driver_profile_edit", drv_obj),
    )


def driver_guide_text() -> str:
    from bot.services.feature_flags import is_enabled

    parts: list[str] = []
    if is_enabled("driver_raw_post"):
        parts.append(
            "💡 <b>E'lon matnini shu yerga tashlang</b> — bot barcha guruhlarga yuboradi."
        )
    hints: list[str] = []
    if is_enabled("driver_wizard"):
        hints.append("«📢 E'lon berish»")
    if is_enabled("driver_auto_post"):
        hints.append("«⏰ Avto-e'lon»")
    if hints:
        parts.append("Yoki " + " / ".join(hints) + " tugmasidan foydalaning.")
    return "\n".join(parts) if parts else "Panel tugmalaridan foydalaning."


async def show_driver_panel(message: Message, driver: Driver) -> None:
    from bot.database.db_requests import get_active_auto_post
    from bot.database.models import async_session_maker
    from bot.services.auto_post import hydrate_last_raw, set_auto_active
    from bot.services.feature_flags import driver_feature_enabled

    # Blok / o'chirilgan — panel ochilmasin
    if driver.is_soft_deleted() or driver.status == "banned":
        await message.answer(
            "⛔ Profilingiz yopiq. Admin bilan bog'laning.",
            reply_markup=main_menu_kb(),
        )
        return

    hydrate_last_raw(driver)
    auto_line = ""
    auto_on = False
    try:
        async with async_session_maker() as session:
            active = await get_active_auto_post(session, driver.telegram_id)
            auto_on = active is not None
            set_auto_active(driver.telegram_id, auto_on)
            if active is not None and driver_feature_enabled("driver_auto_post", driver):
                ends = active.ends_at.astimezone().strftime("%H:%M")
                auto_line = (
                    f"\n⏰ <b>Avto-e'lon yoqilgan</b> "
                    f"(har {active.interval_sec}s, ~{ends} gacha)"
                )
            elif not driver_feature_enabled("driver_auto_post", driver):
                auto_on = False
    except Exception:
        logger.debug("auto status panel fail", exc_info=True)

    extra = (
        f"📅 Obuna: {_fmt_until(driver.subscription_until)}"
        if driver.has_paid_subscription()
        else "📌 Profil tasdiqlangan"
    )
    missing = driver.missing_required_fields()
    miss_line = ""
    if missing:
        labels = ", ".join(DRIVER_FIELD_LABELS[k] for k in missing)
        miss_line = f"\n⚠️ Yetishmayotgan: <b>{labels}</b> (e'lon berishda so'raladi)"
    guide = driver_guide_text()
    guide_block = f"\n\n{guide}" if guide else ""
    await message.answer(
        f"🚘 <b>Haydovchi paneli</b>\n\n"
        f"👤 {driver.full_name}\n"
        f"🚘 {driver.car_model or '—'} · {driver.car_number or '—'}\n"
        f"📞 {driver.phone or '—'}\n"
        f"{extra}{miss_line}{auto_line}{guide_block}\n\n"
        f"⭐ Asosiy guruh: <b>{settings.primary_group_title}</b>",
        reply_markup=_panel_kb(driver, auto_active=auto_on),
    )


async def _ask_next_missing(message: Message, state: FSMContext) -> bool:
    """Keyingi yetishmagan maydonni so'raydi. False = navbat tugadi."""
    data = await state.get_data()
    queue: list[str] = list(data.get("missing_queue") or [])
    optional = bool(data.get("missing_optional"))
    if not queue:
        return False
    field = queue[0]
    await state.update_data(missing_queue=queue, current_missing=field)
    prompt = MISSING_PROMPTS.get(field, f"{field} ni yozing:")
    if field == "phone":
        await message.answer(prompt, reply_markup=contact_kb())
    elif optional or field in {"car_color", "seats_count", "photo_file_id"}:
        await message.answer(prompt, reply_markup=skip_kb())
    else:
        await message.answer(prompt, reply_markup=cancel_kb())
    return True


async def _finish_missing_flow(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    data = await state.get_data()
    resume = data.get("resume_action")
    pending_raw = data.get("pending_raw")
    await state.clear()
    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None:
        await message.answer("Profil topilmadi.", reply_markup=main_menu_kb())
        return
    if resume == "announce":
        if driver.missing_required_fields():
            await message.answer(
                "Majburiy maydonlar hali to'liq emas.",
                reply_markup=_panel_kb(driver),
            )
            return
        await _start_announce(message, state, driver)
        return
    if resume == "raw" and isinstance(pending_raw, dict):
        if driver.missing_required_fields():
            await message.answer(
                "Majburiy maydonlar hali to'liq emas.",
                reply_markup=_panel_kb(driver),
            )
            return
        payload = RawPayload(
            text=str(pending_raw.get("text") or ""),
            photo_file_id=pending_raw.get("photo_file_id"),
            departure_text=pending_raw.get("departure_text"),
        )
        prefer = bool(pending_raw.get("departure_text") or driver.last_departure_text)
        await _offer_or_send_raw(
            message,
            state,
            session,
            driver,
            payload,
            prefer_saved_time=prefer,
        )
        return
    await show_driver_panel(message, driver)


async def ensure_required_or_ask(
    message: Message,
    state: FSMContext,
    driver: Driver,
    *,
    resume_action: str,
    extra_data: dict | None = None,
) -> bool:
    """True = hammasi joyida. False = so'rov boshlandi."""
    missing = driver.missing_required_fields()
    if not missing:
        return True
    keep = dict(extra_data or {})
    await state.clear()
    await state.set_state(DriverMissing.collecting)
    await state.update_data(
        missing_queue=missing,
        missing_optional=False,
        resume_action=resume_action,
        **keep,
    )
    labels = ", ".join(DRIVER_FIELD_LABELS[k] for k in missing)
    await message.answer(
        f"E'lon uchun quyidagilar kerak: <b>{labels}</b>.\n"
        "Faqat yetishmayotganlari so'raladi.",
        reply_markup=cancel_kb(),
    )
    await _ask_next_missing(message, state)
    return False


# ----- / panel tugmalari -----


@router.message(F.text.in_(DRIVER_START_BUTTONS))
async def start_driver_reg(message: Message, state: FSMContext, session: AsyncSession) -> None:
    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is not None:
        if driver.status == DriverStatus.BANNED.value:
            await message.answer("Sizning profilingiz bloklangan. Admin bilan bog'laning.")
            return
        if driver.status == DriverStatus.PENDING.value:
            await message.answer(
                "⏳ Arizangiz ko'rib chiqilmoqda. Tasdiqlangach panel ochiladi.",
                reply_markup=main_menu_kb(),
            )
            return
        if driver.status == DriverStatus.REJECTED.value:
            await _offer_rejected_resubmit(message, driver)
            return
        if driver.is_legacy_or_approved():
            if driver.is_access_valid():
                await show_driver_panel(message, driver)
                return
            await message.answer(
                "Obuna muddati tugagan. Qayta ulanish uchun admin oylik to'lovni tasdiqlashi kerak.\n"
                "Admin bilan bog'laning.",
                reply_markup=main_menu_kb(),
            )
            await notify_admins(
                message.bot,
                f"💳 Haydovchi qayta ulanmoqchi:\n"
                f"ID: <code>{user.id}</code>\n"
                f"Ism: {driver.full_name}\n"
                f"Mashina: {driver.car_model} {driver.car_number}",
            )
            return

    await _start_full_registration(message, state, prefill_name=user.full_name)


async def _start_full_registration(
    message: Message,
    state: FSMContext,
    *,
    prefill_name: str | None = None,
) -> None:
    await state.clear()
    await state.set_state(DriverReg.name)
    if prefill_name and len(prefill_name.strip()) >= 3:
        await state.update_data(suggested_name=prefill_name.strip())
    suggested = (prefill_name or "").strip()
    if suggested and len(suggested) >= 3:
        await message.answer(
            "🚖 <b>Haydovchi bo'lish</b>\n\n"
            "Ariza adminlarga yuboriladi. Tasdiqlangach panel ochiladi.\n\n"
            f"Ismingiz: <b>{suggested}</b>\n"
            "To'g'ri bo'lsa tugmani bosing, yoki boshqa ism yozing:",
            reply_markup=driver_name_kb(suggested),
        )
        return
    await message.answer(
        "🚖 <b>Haydovchi bo'lish</b>\n\n"
        "Ariza adminlarga yuboriladi. Tasdiqlangach panel ochiladi.\n\n"
        "To'liq ismingizni yozing:",
        reply_markup=cancel_kb(),
    )


async def _offer_rejected_resubmit(message: Message, driver: Driver) -> None:
    color = driver.car_color or "—"
    seats = driver.seats_count if driver.seats_count else "—"
    await message.answer(
        "Arizangiz rad etilgan. Oldingi ma'lumotlar saqlangan:\n\n"
        f"👤 {driver.full_name}\n"
        f"📞 {driver.phone or '—'}\n"
        f"🚘 {driver.car_model or '—'} · {driver.car_number or '—'}\n"
        f"🎨 {color} · O'rin: {seats}\n\n"
        "Shu ma'lumot bilan qayta yuborishingiz yoki qayta to'ldirishingiz mumkin.",
        reply_markup=rejected_resubmit_kb(),
    )


@router.message(F.text == BTN_ANNOUNCE)
async def on_announce(message: Message, state: FSMContext, session: AsyncSession) -> None:
    from bot.services.feature_flags import is_enabled

    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None or not driver.is_legacy_or_approved():
        await message.answer(
            "Avval haydovchi sifatida ro'yxatdan o'ting.",
            reply_markup=main_menu_kb(),
        )
        return
    if not is_enabled("driver_wizard"):
        await state.clear()
        await show_driver_panel(message, driver)
        return
    if driver.status == DriverStatus.BANNED.value:
        await message.answer("Profilingiz bloklangan.")
        return
    if not await ensure_required_or_ask(message, state, driver, resume_action="announce"):
        return
    await _start_announce(message, state, driver)


def _announce_direction_kb() -> ReplyKeyboardMarkup:
    return announce_direction_kb()


def _announce_seed(kind: str, direction: str, seats: str) -> tuple[str, str | None]:
    """E'lon matni + seats_hint. Kartada pochta/joy avtomatik chiqadi."""
    origin, dest = DIRECTION_LABELS.get(direction, ("Beshariq", "Toshkent"))
    route = f"{origin}dan {dest}ga"
    if kind == "parcel":
        return f"{route} pochta olamiz", None
    seats_part = seats.strip() or "joy"
    if seats_part.isdigit():
        joy = f"{seats_part} joy bor"
    elif "butun" in seats_part.lower() or "salon" in seats_part.lower():
        joy = "butun salon"
    else:
        joy = f"{seats_part} joy bor" if "joy" not in seats_part.lower() else seats_part
    if kind == "both":
        return f"{route} {joy}, pochta olamiz", seats_part
    return f"{route} {joy}", seats_part


async def _after_announce_details(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    driver: Driver,
) -> None:
    """Joy/pochta tanlangach — vaqt so'rash yoki darhol e'lon."""
    del session
    await state.set_state(DriverAnnounce.departure)
    await message.answer(
        "🕐 Ketish vaqtini tanlang:",
        reply_markup=departure_time_kb(
            driver.last_departure_text,
            prefix="adep",
            show_back=True,
        ),
    )


async def _ask_announce_kind(message: Message, state: FSMContext) -> None:
    await state.set_state(DriverAnnounce.kind)
    data = await state.get_data()
    direction = data.get("direction")
    route = _route_label(str(direction) if direction else None)
    extra = ""
    if data.get("direction_from_profile"):
        extra = (
            f"Yo'nalish profildan: <b>{route}</b>. "
            "Boshqa yo'nalish uchun «⬅️ Orqaga».\n\n"
        )
    await message.answer(
        f"{extra}E'lon turini tanlang:\n"
        "• <b>Yo'lovchi + pochta</b> — odam ham, pochta ham olaman\n"
        "• <b>Yo'lovchi</b> — faqat odam\n"
        "• <b>Faqat pochta</b> — odam olmayman",
        reply_markup=announce_kind_kb(with_back=True),
    )


async def _ask_announce_seats(
    message: Message,
    state: FSMContext,
    driver: Driver,
) -> None:
    await state.set_state(DriverAnnounce.free_seats)
    hint = ""
    if driver.seats_count:
        hint = f"Profilda <b>{driver.seats_count}</b> o'rin. Shu bilan davom etishingiz mumkin.\n"
    await message.answer(
        f"{hint}Nechta bo'sh joy bor?",
        reply_markup=announce_seats_kb(default_seats=driver.seats_count),
    )


async def _start_announce(
    message: Message,
    state: FSMContext,
    driver: Driver | None = None,
) -> None:
    await state.clear()
    preferred = getattr(driver, "preferred_direction", None) if driver else None
    if preferred in DIRECTION_LABELS:
        await state.update_data(direction=preferred, direction_from_profile=True)
        await _ask_announce_kind(message, state)
        return
    await state.set_state(DriverAnnounce.direction)
    await message.answer(
        "Yo'nalishni tanlang:",
        reply_markup=_announce_direction_kb(),
    )


@router.message(DriverAnnounce.kind, F.text.in_(set(ANN_KIND_BY_BTN)))
async def announce_kind(message: Message, state: FSMContext, session: AsyncSession) -> None:
    kind = ANN_KIND_BY_BTN[message.text or ""]
    await state.update_data(announce_kind=kind)

    if kind == "parcel":
        user = message.from_user
        if user is None:
            return
        driver = await get_driver(session, user.id)
        if driver is None:
            await state.clear()
            await message.answer("Profil topilmadi.", reply_markup=main_menu_kb())
            return
        await state.update_data(free_seats="")
        await _after_announce_details(message, state, session, driver)
        return

    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None:
        await state.clear()
        await message.answer("Profil topilmadi.", reply_markup=main_menu_kb())
        return
    await _ask_announce_seats(message, state, driver)


@router.message(DriverAnnounce.kind, F.text == BTN_BACK)
async def announce_kind_back(message: Message, state: FSMContext) -> None:
    await state.update_data(direction_from_profile=False)
    await state.set_state(DriverAnnounce.direction)
    await message.answer(
        "Yo'nalishni tanlang:",
        reply_markup=_announce_direction_kb(),
    )


@router.message(DriverAnnounce.kind, F.text == BTN_CANCEL)
async def announce_kind_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id if message.from_user else None
    await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))


@router.message(DriverAnnounce.direction, F.text.in_({BTN_BT, BTN_TB}))
async def announce_direction(message: Message, state: FSMContext) -> None:
    direction = DIRECTION_BY_BTN[message.text or ""]
    await state.update_data(direction=direction, direction_from_profile=False)
    await _ask_announce_kind(message, state)


@router.message(DriverAnnounce.direction, F.text == BTN_CANCEL)
async def announce_dir_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id if message.from_user else None
    await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))


@router.message(DriverAnnounce.free_seats, F.text)
async def announce_seats(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        uid = message.from_user.id if message.from_user else None
        await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))
        return
    if message.text == BTN_BACK:
        await _ask_announce_kind(message, state)
        return
    seats = (message.text or "").strip()
    if seats.endswith("(profil)"):
        seats = seats.replace("(profil)", "").strip()
    if len(seats) < 1 or len(seats) > 40:
        await message.answer("Bo'sh joy sonini tanlang yoki yozing (masalan: 2).")
        return
    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None:
        await state.clear()
        await message.answer("Profil topilmadi.", reply_markup=main_menu_kb())
        return
    from bot.database.models import async_session_maker
    from bot.handlers.auto_post import looks_like_no_seats, maybe_stop_auto_for_no_seats

    if looks_like_no_seats(seats):
        await maybe_stop_auto_for_no_seats(
            message.bot, async_session_maker, user.id, seats
        )
    await state.update_data(free_seats=seats)
    await _after_announce_details(message, state, session, driver)


async def _publish_wizard_announce(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    driver: Driver,
    departure: str,
) -> None:
    data = await state.get_data()
    direction = data.get("direction")
    seats = data.get("free_seats") or ""
    kind = data.get("announce_kind") or "taxi"
    if not direction:
        await state.clear()
        await message.answer("Xatolik. Qaytadan urinib ko'ring.", reply_markup=_panel_kb(driver))
        return

    await update_driver_fields(session, driver.telegram_id, last_departure_text=departure)
    await session.commit()
    driver.last_departure_text = departure

    seed, seats_hint = _announce_seed(str(kind), str(direction), str(seats))
    payload = RawPayload(
        text=seed,
        photo_file_id=driver.photo_file_id,
        departure_text=departure,
        seats_hint=seats_hint,
        direction=direction,
    )

    bot = message.bot
    chat_id = message.chat.id
    await state.clear()

    ok: list[int] = []
    failed: list[tuple[int, str]] = []
    main_id, main_err, _mid = await post_to_main(bot, driver, payload)
    if main_id is not None and main_err is None:
        ok.append(main_id)
    elif main_id is not None:
        failed.append((main_id, main_err or "xato"))

    async def _rest() -> None:
        skip = {main_id} if main_id is not None else set()
        rest_ok, rest_fail, _mids = await post_to_rest(bot, driver, payload, skip_chat_ids=skip)
        all_ok = ok + rest_ok
        all_fail = failed + rest_fail
        if all_ok:
            await _persist_last_announce(driver.telegram_id, payload)
            record_post(driver.telegram_id)
        await bot.send_message(
            chat_id,
            format_result(all_ok, all_fail),
            reply_markup=_panel_kb(driver),
        )

    asyncio.create_task(_rest(), name=f"wizard-post-{driver.telegram_id}")


@router.callback_query(DriverAnnounce.departure, F.data.startswith("adep:"))
async def announce_departure_cb(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    code = callback.data.split(":", 1)[1]
    if code == "cancel":
        await state.clear()
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        await callback.message.answer("Bekor qilindi.", reply_markup=_panel_kb(user.id))
        await callback.answer()
        return

    driver = await get_driver(session, user.id)
    if driver is None:
        await state.clear()
        await callback.answer("Profil topilmadi.", show_alert=True)
        return

    if code == "back":
        data = await state.get_data()
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        if (data.get("announce_kind") or "") == "parcel":
            await _ask_announce_kind(callback.message, state)
        else:
            await _ask_announce_seats(callback.message, state, driver)
        await callback.answer()
        return

    if code == "custom":
        await state.set_state(DriverAnnounce.custom_time)
        await callback.message.answer(
            "Ketish vaqtini yozing:\n"
            "<i>Masalan: Bugun soat 18:00 da Beshariqdan</i>",
            reply_markup=cancel_kb(),
        )
        await callback.answer()
        return

    if code == "last":
        departure = normalize_departure(driver.last_departure_text or "")
        if not departure:
            await callback.answer("Oxirgi vaqt yo'q.", show_alert=True)
            return
    else:
        departure = resolve_template(code)
        if not departure:
            await callback.answer("Noto'g'ri tanlov.", show_alert=True)
            return

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.answer(departure)
    await _publish_wizard_announce(callback.message, state, session, driver, departure)


@router.message(DriverAnnounce.custom_time, F.text)
async def announce_custom_time(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        uid = message.from_user.id if message.from_user else None
        await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))
        return
    departure = normalize_departure(message.text or "")
    if not departure:
        await message.answer(
            "Ketish vaqtini matn bilan yozing.",
            reply_markup=cancel_kb(),
        )
        return
    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None:
        await state.clear()
        await message.answer("Profil topilmadi.", reply_markup=main_menu_kb())
        return
    await _publish_wizard_announce(message, state, session, driver, departure)


@router.message(DriverAnnounce.departure, F.text == BTN_CANCEL)
async def announce_dep_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id if message.from_user else None
    await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))


# ----- Xom e'lon: lichkaga matn / forward / rasm -----


def _extract_raw_payload(message: Message) -> RawPayload | None:
    """Forward header'siz matn/caption (+ ixtiyoriy rasm)."""
    text = (message.text or message.caption or "").strip()
    photo_id = message.photo[-1].file_id if message.photo else None
    if not text and not photo_id:
        return None
    return RawPayload(text=text, photo_file_id=photo_id)


async def _active_driver_or_none(
    message: Message,
    session: AsyncSession,
) -> Driver | None:
    user = message.from_user
    if user is None:
        return None
    driver = await get_driver(session, user.id)
    if driver is None:
        return None
    if not driver.is_legacy_or_approved() or not driver.is_access_valid():
        return None
    return driver


async def _ask_raw_departure(
    message: Message,
    state: FSMContext,
    driver: Driver,
    payload: RawPayload,
    *,
    prefer_saved: bool = False,
) -> None:
    """Vaqt so'rash. prefer_saved=True (takrorlash) — saqlangan bilan preview."""
    from bot.services.feature_flags import is_enabled

    await state.update_data(
        raw_text=payload.text,
        raw_photo=payload.photo_file_id,
    )
    saved = normalize_departure(
        payload.departure_text or driver.last_departure_text or ""
    )
    # Flag o'chiq: so'ralmasin — oxirgi yoki "Hozir yuryapman"
    if not is_enabled("driver_ask_time"):
        departure = saved or resolve_template("now") or "Hozir yuryapman"
        await state.update_data(departure_text=departure)
        await _show_raw_preview(
            message, state, driver, payload.text, payload.photo_file_id, departure
        )
        return
    if prefer_saved and saved:
        await state.update_data(departure_text=saved)
        await _show_raw_preview(message, state, driver, payload.text, payload.photo_file_id, saved)
        return
    await state.set_state(DriverRawPost.departure)
    await message.answer(
        "🕐 Ketish vaqtini tanlang:",
        reply_markup=departure_time_kb(driver.last_departure_text, prefix="dep"),
    )


async def _show_raw_preview(
    message: Message,
    state: FSMContext,
    driver: Driver,
    raw_text: str,
    photo_file_id: str | None,
    departure: str,
) -> None:
    await state.set_state(DriverRawPost.confirm)
    await state.update_data(
        raw_text=raw_text,
        raw_photo=photo_file_id,
        departure_text=departure,
    )
    from bot.services.driver_card import resolve_announce_photo

    preview = compose_body(
        raw_text,
        driver,
        for_caption=True,
        departure_text=departure,
    )
    photo = resolve_announce_photo(driver, photo_file_id)
    await message.answer("👀 <b>Oldindan ko'rish</b> — guruhda shunday chiqadi:")
    if photo:
        await message.answer_photo(
            photo=photo,
            caption=(preview or "📷")[:1024],
            reply_markup=raw_post_confirm_kb(),
        )
    else:
        await message.answer(preview or "—", reply_markup=raw_post_confirm_kb())
    await message.answer(
        "Tasdiqlang, vaqtni o'zgartiring yoki bekor qiling.",
        reply_markup=_panel_kb(driver),
    )


async def _offer_or_send_raw(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    driver: Driver,
    payload: RawPayload,
    *,
    prefer_saved_time: bool = False,
) -> None:
    from bot.services.feature_flags import is_enabled

    if not is_enabled("driver_raw_post"):
        await state.clear()
        await show_driver_panel(message, driver)
        return
    allowed, wait_sec = check_post_limit(driver.telegram_id)
    if not allowed:
        mins = max(1, (wait_sec + 59) // 60)
        await message.answer(
            f"⏳ Soatlik limit ({settings.driver_post_limit_per_hour} ta) to'ldi.\n"
            f"Taxminan <b>{mins}</b> daqiqadan keyin qayta urinib ko'ring.",
            reply_markup=_panel_kb(driver),
        )
        return

    # Asl matndan eski 🕐 qatorini ajratib olish
    clean_text = strip_departure_line(payload.text)
    payload = RawPayload(
        text=clean_text,
        photo_file_id=payload.photo_file_id,
        departure_text=payload.departure_text,
    )
    await _ask_raw_departure(
        message,
        state,
        driver,
        payload,
        prefer_saved=prefer_saved_time,
    )


async def _dispatch_raw(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    driver: Driver,
    payload: RawPayload,
) -> None:
    if payload.departure_text:
        await update_driver_fields(
            session,
            driver.telegram_id,
            last_departure_text=payload.departure_text,
        )
        await session.commit()
        driver.last_departure_text = payload.departure_text

    await state.clear()
    bot = message.bot
    chat_id = message.chat.id

    ok: list[int] = []
    failed: list[tuple[int, str]] = []
    main_id, main_err, _mid = await post_to_main(bot, driver, payload)
    if main_id is not None and main_err is None:
        ok.append(main_id)
    elif main_id is not None:
        failed.append((main_id, main_err or "xato"))

    async def _rest() -> None:
        skip = {main_id} if main_id is not None else set()
        rest_ok, rest_fail, _mids = await post_to_rest(
            bot, driver, payload, skip_chat_ids=skip
        )
        all_ok = ok + rest_ok
        all_fail = failed + rest_fail
        if all_ok:
            await _persist_last_announce(driver.telegram_id, payload)
            record_post(driver.telegram_id)
        await bot.send_message(
            chat_id,
            format_result(all_ok, all_fail),
            reply_markup=_panel_kb(driver),
        )

    asyncio.create_task(_rest(), name=f"raw-post-{driver.telegram_id}")


@router.message(F.text == BTN_REPEAT_LAST)
async def on_repeat_last(message: Message, state: FSMContext, session: AsyncSession) -> None:
    from bot.services.feature_flags import is_enabled

    driver = await _active_driver_or_none(message, session)
    if driver is None:
        await message.answer(
            "Avval haydovchi sifatida ro'yxatdan o'ting.",
            reply_markup=main_menu_kb(),
        )
        return
    if not is_enabled("driver_raw_post"):
        await state.clear()
        await show_driver_panel(message, driver)
        return
    last = get_last_raw(driver.telegram_id)
    if last is None:
        await message.answer(
            "Hali xom e'lon yuborilmagan. Matnni shu yerga tashlang.",
            reply_markup=_panel_kb(driver),
        )
        return
    # Saqlangan vaqtni birga olib kelish
    dep = last.departure_text or driver.last_departure_text
    payload = RawPayload(
        text=last.text,
        photo_file_id=last.photo_file_id,
        departure_text=dep,
    )
    if not await ensure_required_or_ask(
        message,
        state,
        driver,
        resume_action="raw",
        extra_data={
            "pending_raw": {
                "text": payload.text,
                "photo_file_id": payload.photo_file_id,
                "departure_text": payload.departure_text,
            }
        },
    ):
        return
    await _offer_or_send_raw(
        message, state, session, driver, payload, prefer_saved_time=True
    )


@router.callback_query(DriverRawPost.departure, F.data.startswith("dep:"))
async def raw_departure_cb(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    code = callback.data.split(":", 1)[1]
    data = await state.get_data()
    raw_text = str(data.get("raw_text") or "")
    raw_photo = data.get("raw_photo")

    if code == "cancel":
        await state.clear()
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        await callback.message.answer("Bekor qilindi.", reply_markup=_panel_kb(user.id))
        await callback.answer()
        return

    driver = await get_driver(session, user.id)
    if driver is None:
        await state.clear()
        await callback.answer("Profil topilmadi.", show_alert=True)
        return

    if code == "custom":
        await state.set_state(DriverRawPost.custom_time)
        await callback.message.answer(
            "Ketish vaqtini yozing:\n"
            "<i>Masalan: Bugun soat 18:00 da Beshariqdan</i>",
            reply_markup=cancel_kb(),
        )
        await callback.answer()
        return

    if code == "last":
        departure = normalize_departure(driver.last_departure_text or "")
        if not departure:
            await callback.answer("Oxirgi vaqt yo'q — shablon tanlang.", show_alert=True)
            return
    else:
        departure = resolve_template(code)
        if not departure:
            await callback.answer("Noto'g'ri tanlov.", show_alert=True)
            return

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.answer(departure)

    if settings.driver_raw_confirm:
        await _show_raw_preview(
            callback.message, state, driver, raw_text, raw_photo, departure
        )
        return

    payload = RawPayload(text=raw_text, photo_file_id=raw_photo, departure_text=departure)
    await _dispatch_raw(callback.message, state, session, driver, payload)


@router.message(DriverRawPost.custom_time, F.text)
async def raw_custom_time(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        uid = message.from_user.id if message.from_user else None
        await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))
        return
    departure = normalize_departure(message.text or "")
    if not departure:
        await message.answer(
            "Ketish vaqtini matn bilan yozing.",
            reply_markup=cancel_kb(),
        )
        return
    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None:
        await state.clear()
        await message.answer("Profil topilmadi.", reply_markup=main_menu_kb())
        return
    data = await state.get_data()
    raw_text = str(data.get("raw_text") or "")
    raw_photo = data.get("raw_photo")
    if settings.driver_raw_confirm:
        await _show_raw_preview(message, state, driver, raw_text, raw_photo, departure)
        return
    payload = RawPayload(text=raw_text, photo_file_id=raw_photo, departure_text=departure)
    await _dispatch_raw(message, state, session, driver, payload)


@router.message(DriverRawPost.departure, F.text == BTN_CANCEL)
async def raw_dep_cancel_btn(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id if message.from_user else None
    await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))


@router.message(DriverRawPost.confirm, F.text == BTN_CANCEL)
async def raw_confirm_cancel_btn(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id if message.from_user else None
    await message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))


@router.message(DriverRawPost.confirm, F.text | F.photo)
async def raw_confirm_waiting(message: Message) -> None:
    await message.answer("Pastdagi ✅ / 🕐 / ❌ tugmalarini bosing.")


@router.callback_query(DriverRawPost.confirm, F.data == "rawpost:cancel")
async def raw_post_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    uid = callback.from_user.id if callback.from_user else None
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))
    await callback.answer("Bekor qilindi")


@router.callback_query(DriverRawPost.confirm, F.data == "rawpost:changetime")
async def raw_post_change_time(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer()
        return
    driver = await get_driver(session, user.id)
    last = driver.last_departure_text if driver else None
    await state.set_state(DriverRawPost.departure)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer(
        "🕐 Yangi ketish vaqtini tanlang:",
        reply_markup=departure_time_kb(last, prefix="dep"),
    )
    await callback.answer()


@router.callback_query(DriverRawPost.confirm, F.data == "rawpost:ok")
async def raw_post_ok(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer()
        return
    data = await state.get_data()
    departure = normalize_departure(str(data.get("departure_text") or ""))
    if not departure:
        await callback.answer("Avval ketish vaqtini tanlang.", show_alert=True)
        return
    payload = RawPayload(
        text=str(data.get("raw_text") or ""),
        photo_file_id=data.get("raw_photo"),
        departure_text=departure,
    )
    if not payload.text and not payload.photo_file_id:
        await state.clear()
        await callback.answer("E'lon topilmadi.", show_alert=True)
        return

    driver = await get_driver(session, user.id)
    if driver is None or not driver.is_legacy_or_approved() or not driver.is_access_valid():
        await state.clear()
        await callback.answer("Ruxsat yo'q.", show_alert=True)
        return

    allowed, wait_sec = check_post_limit(driver.telegram_id)
    if not allowed:
        mins = max(1, (wait_sec + 59) // 60)
        await state.clear()
        await callback.answer(f"Limit. ~{mins} daqiqa kuting.", show_alert=True)
        return

    await update_driver_fields(
        session, driver.telegram_id, last_departure_text=departure
    )
    await session.commit()
    driver.last_departure_text = departure

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass

    bot = callback.bot
    chat_id = callback.message.chat.id if callback.message else user.id
    await state.clear()

    ok: list[int] = []
    failed: list[tuple[int, str]] = []
    main_id, main_err, _mid = await post_to_main(bot, driver, payload)
    if main_id is not None and main_err is None:
        ok.append(main_id)
        await callback.answer("Yuborildi")
    elif main_id is not None:
        failed.append((main_id, main_err or "xato"))
        await callback.answer("Xato", show_alert=True)
    else:
        await callback.answer("Guruhlar yo'q", show_alert=True)

    async def _rest() -> None:
        skip = {main_id} if main_id is not None else set()
        rest_ok, rest_fail, _mids = await post_to_rest(
            bot, driver, payload, skip_chat_ids=skip
        )
        all_ok = ok + rest_ok
        all_fail = failed + rest_fail
        if all_ok:
            await _persist_last_announce(driver.telegram_id, payload)
            record_post(driver.telegram_id)
        await bot.send_message(
            chat_id,
            format_result(all_ok, all_fail),
            reply_markup=_panel_kb(driver),
        )

    asyncio.create_task(_rest(), name=f"raw-post-{driver.telegram_id}")


def _route_label(direction: str | None) -> str:
    if not direction:
        return "—"
    pair = DIRECTION_LABELS.get(direction)
    if not pair:
        return direction
    return f"{pair[0]} ➡️ {pair[1]}"


def _profile_text(driver: Driver) -> str:
    dep = (driver.last_departure_text or "").strip() or "—"
    seats = driver.seats_count if driver.seats_count else "—"
    req = driver.missing_required_fields()
    lines = [
        "👤 <b>Profilingiz</b>\n",
        f"Ism: <b>{driver.full_name}</b>",
        f"Telefon: <code>{driver.phone or '—'}</code>",
        f"Mashina: <b>{driver.car_model or '—'}</b>",
        f"Rang: {driver.car_color or '—'}",
        f"Davlat raqami: <code>{driver.car_number or '—'}</code>",
        f"O'rinlar: <b>{seats}</b>",
        f"Yo'nalish: {_route_label(getattr(driver, 'preferred_direction', None))}",
        f"🕐 Ketish vaqti: <b>{dep}</b>",
        f"Rasm: {'bor' if driver.photo_file_id else 'yo‘q'}",
    ]
    if req:
        lines.append(
            "\n⚠️ Majburiy yetishmayapti: "
            + ", ".join(DRIVER_FIELD_LABELS[k] for k in req)
        )
    lines.append("\nPastdan kerakli maydonni o'zgartiring.")
    return "\n".join(lines)


async def show_profile_view(
    target: Message,
    driver: Driver,
    *,
    as_reply: bool = True,
    ask_ready: bool = False,
) -> None:
    """Profil matni + rasm preview + tahrir tugmalari."""
    from bot.services.auto_post import is_auto_active
    from bot.services.feature_flags import is_enabled

    if not is_enabled("driver_profile_edit"):
        await target.answer("Panel:", reply_markup=_panel_kb(driver))
        return
    text = _profile_text(driver)
    if is_auto_active(driver.telegram_id) and is_enabled("driver_auto_post"):
        text += "\n\n⏰ <b>Avto-e'lon yoqilgan</b>"
    kb = profile_edit_kb(show_photo=is_enabled("driver_photo_edit"))
    panel = _panel_kb(driver)
    if driver.photo_file_id:
        try:
            await target.answer_photo(
                photo=driver.photo_file_id,
                caption=text[:1024],
                reply_markup=kb,
            )
            if ask_ready:
                await target.answer(
                    "Shu holatda taksi profilingiz e'lonlarga chiqaveradimi?\n"
                    "Telefon, mashina, rasm — hammasi shu ko'rinishda bo'ladi.",
                    reply_markup=profile_ready_kb(),
                )
            elif as_reply:
                await target.answer("Panel:", reply_markup=panel)
            return
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    await target.answer(text, reply_markup=kb)
    if ask_ready:
        await target.answer(
            "Shu holatda taksi profilingiz e'lonlarga chiqaveradimi?\n"
            "Telefon, mashina, rasm — hammasi shu ko'rinishda bo'ladi.",
            reply_markup=profile_ready_kb(),
        )
    elif as_reply:
        await target.answer("Panel:", reply_markup=panel)


async def _profile_saved(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    user_id: int,
) -> None:
    await state.clear()
    driver = await get_driver(session, user_id)
    if driver is None:
        await message.answer("Profil topilmadi.", reply_markup=main_menu_kb())
        return
    await message.answer("✅ Saqlandi.", reply_markup=_panel_kb(driver))
    await show_profile_view(message, driver, ask_ready=False)


@router.callback_query(F.data == "profok:yes")
async def profile_ready_yes(callback: CallbackQuery, session: AsyncSession) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer()
        return
    driver = await get_driver(session, user.id)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer(
        "✅ Tayyor. Keyingi e'lonlarda shu profil ishlatiladi:\n"
        "ism, telefon, mashina, rasm va boshqa ma'lumotlar.",
        reply_markup=_panel_kb(driver),
    )
    await callback.answer("Tasdiqlandi")


@router.callback_query(F.data == "profok:edit")
async def profile_ready_edit(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer()
        return
    driver = await get_driver(session, user.id)
    if driver is None:
        await callback.answer("Profil topilmadi.", show_alert=True)
        return
    await state.clear()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await show_profile_view(callback.message, driver, ask_ready=False)
    await callback.answer()


@router.message(F.text == BTN_PROFILE)
async def on_profile(message: Message, state: FSMContext, session: AsyncSession) -> None:
    from bot.services.feature_flags import is_enabled

    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None or not driver.is_legacy_or_approved():
        await message.answer("Haydovchi profili yo'q.", reply_markup=main_menu_kb())
        return
    if not driver.is_access_valid():
        await message.answer(
            "Profilingiz hozir faol emas. Admin bilan bog'laning.",
            reply_markup=main_menu_kb(),
        )
        return
    await state.clear()
    if not is_enabled("driver_profile_edit"):
        await show_driver_panel(message, driver)
        return
    await show_profile_view(message, driver)


@router.callback_query(F.data == "prof:back")
async def profile_back_cb(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer()
        return
    await state.clear()
    driver = await get_driver(session, user.id)
    if driver is None:
        await callback.answer("Profil topilmadi.", show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await show_profile_view(callback.message, driver)
    await callback.answer()


@router.callback_query(F.data == "prof:abort")
async def profile_abort_cb(callback: CallbackQuery, state: FSMContext) -> None:
    user = callback.from_user
    await state.clear()
    uid = user.id if user else None
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer("Bekor qilindi.", reply_markup=_panel_kb(uid))
    await callback.answer()


@router.callback_query(F.data.startswith("prof:"))
async def profile_edit_start(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    from bot.services.feature_flags import is_enabled

    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    field = callback.data.split(":", 1)[1]
    if field in {"back", "abort"}:
        return
    driver = await get_driver(session, user.id)
    if driver is None or not driver.is_legacy_or_approved() or not driver.is_access_valid():
        await callback.answer("Ruxsat yo'q.", show_alert=True)
        return
    if not is_enabled("driver_profile_edit"):
        await state.clear()
        await show_driver_panel(callback.message, driver)
        await callback.answer()
        return

    await state.update_data(edit_field=field)

    if field == "time":
        await state.set_state(DriverProfileEdit.picking_time)
        await callback.message.answer(
            "🕐 Ketish vaqti shablonini tanlang:",
            reply_markup=departure_time_kb(driver.last_departure_text, prefix="profdep"),
        )
        await callback.answer()
        return

    if field == "seats":
        await state.set_state(DriverProfileEdit.waiting)
        await callback.message.answer(
            "O'rinlar sonini tanlang:",
            reply_markup=profile_seats_kb(),
        )
        await callback.answer()
        return

    if field == "route":
        await state.set_state(DriverProfileEdit.waiting)
        await callback.message.answer(
            "Default yo'nalishni tanlang:",
            reply_markup=profile_route_kb(),
        )
        await callback.answer()
        return

    if field == "photo":
        from bot.services.feature_flags import is_enabled

        if not is_enabled("driver_photo_edit"):
            await state.clear()
            await show_profile_view(callback.message, driver)
            await callback.answer()
            return
        await state.set_state(DriverProfileEdit.waiting)
        await callback.message.answer(
            "Yangi mashina rasmini yuboring yoki rasmni o'chiring:",
            reply_markup=profile_photo_kb(),
        )
        await callback.answer()
        return

    prompt = PROFILE_FIELD_PROMPTS.get(field)
    if not prompt:
        await callback.answer("Noma'lum maydon.", show_alert=True)
        return
    await state.set_state(DriverProfileEdit.waiting)
    with_contact = field == "phone"
    await callback.message.answer(
        prompt,
        reply_markup=profile_edit_nav_kb(with_contact=with_contact),
    )
    await callback.answer()


@router.callback_query(DriverProfileEdit.waiting, F.data.startswith("profseats:"))
async def profile_seats_cb(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    try:
        seats = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Noto'g'ri.", show_alert=True)
        return
    if seats not in {1, 2, 3, 4}:
        await callback.answer("1–4 tanlang.", show_alert=True)
        return
    await update_driver_fields(session, user.id, seats_count=seats)
    await session.commit()
    await callback.answer("Saqlandi")
    await _profile_saved(callback.message, state, session, user.id)


@router.callback_query(DriverProfileEdit.waiting, F.data.startswith("profroute:"))
async def profile_route_cb(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    code = callback.data.split(":", 1)[1]
    if code == "clear":
        await update_driver_fields(session, user.id, clear_direction=True)
    elif code in DIRECTION_LABELS:
        await update_driver_fields(session, user.id, preferred_direction=code)
    else:
        await callback.answer("Noto'g'ri.", show_alert=True)
        return
    await session.commit()
    await callback.answer("Saqlandi")
    await _profile_saved(callback.message, state, session, user.id)


@router.callback_query(DriverProfileEdit.picking_time, F.data.startswith("profdep:"))
async def profile_time_cb(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    code = callback.data.split(":", 1)[1]
    if code == "cancel":
        await state.clear()
        driver = await get_driver(session, user.id)
        if driver:
            await show_profile_view(callback.message, driver)
        await callback.answer()
        return
    driver = await get_driver(session, user.id)
    if driver is None:
        await state.clear()
        await callback.answer("Profil topilmadi.", show_alert=True)
        return
    if code == "custom":
        await state.set_state(DriverProfileEdit.custom_time)
        await callback.message.answer(
            "Ketish vaqtini yozing:",
            reply_markup=profile_edit_nav_kb(),
        )
        await callback.answer()
        return
    if code == "last":
        departure = normalize_departure(driver.last_departure_text or "")
        if not departure:
            await callback.answer("Oxirgi vaqt yo'q.", show_alert=True)
            return
    else:
        departure = resolve_template(code)
        if not departure:
            await callback.answer("Noto'g'ri.", show_alert=True)
            return
    await update_driver_fields(session, user.id, last_departure_text=departure)
    await session.commit()
    await callback.answer("Saqlandi")
    await _profile_saved(callback.message, state, session, user.id)


@router.message(DriverProfileEdit.custom_time, F.text)
async def profile_time_custom(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = message.from_user
    if user is None:
        return
    text = (message.text or "").strip()
    if text in {BTN_BACK, BTN_ABORT, BTN_CANCEL}:
        await state.clear()
        driver = await get_driver(session, user.id)
        if text == BTN_BACK and driver:
            await show_profile_view(message, driver)
        else:
            await message.answer("Bekor qilindi.", reply_markup=_panel_kb(user.id))
        return
    departure = normalize_departure(text)
    if not departure:
        await message.answer(
            "Ketish vaqtini matn bilan yozing.",
            reply_markup=profile_edit_nav_kb(),
        )
        return
    await update_driver_fields(session, user.id, last_departure_text=departure)
    await session.commit()
    await _profile_saved(message, state, session, user.id)


@router.message(DriverProfileEdit.waiting, F.contact)
async def profile_edit_contact(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = message.from_user
    if user is None:
        return
    data = await state.get_data()
    if data.get("edit_field") != "phone":
        await message.answer("Hozir telefon kutilmayapti.")
        return
    if message.contact and message.contact.user_id and message.contact.user_id != user.id:
        await message.answer(
            "Faqat o'z raqamingizni yuboring.",
            reply_markup=profile_edit_nav_kb(with_contact=True),
        )
        return
    phone = _normalize_phone(message.contact.phone_number if message.contact else "")
    if not phone:
        await message.answer(
            "Raqam o'qilmadi.",
            reply_markup=profile_edit_nav_kb(with_contact=True),
        )
        return
    await update_driver_fields(session, user.id, phone=phone)
    await session.commit()
    await _profile_saved(message, state, session, user.id)


@router.message(DriverProfileEdit.waiting, F.photo)
async def profile_edit_photo(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = message.from_user
    if user is None:
        return
    data = await state.get_data()
    if data.get("edit_field") != "photo":
        await message.answer("Hozir rasm kutilmayapti. Matn yuboring.")
        return
    photo = message.photo[-1]
    await update_driver_fields(session, user.id, photo_file_id=photo.file_id)
    await session.commit()
    await _profile_saved(message, state, session, user.id)


@router.message(DriverProfileEdit.waiting, F.text)
async def profile_edit_text(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = message.from_user
    if user is None:
        return
    text = (message.text or "").strip()
    if text in {BTN_BACK, BTN_ABORT, BTN_CANCEL}:
        await state.clear()
        driver = await get_driver(session, user.id)
        if text == BTN_BACK and driver:
            await show_profile_view(message, driver)
        else:
            await message.answer("Bekor qilindi.", reply_markup=_panel_kb(user.id))
        return

    data = await state.get_data()
    field = data.get("edit_field")

    if field == "photo":
        if text == BTN_DELETE_PHOTO:
            await update_driver_fields(session, user.id, clear_photo=True)
            await session.commit()
            await _profile_saved(message, state, session, user.id)
            return
        await message.answer(
            "Rasm yuboring yoki «🗑 Rasmni o'chirish»ni bosing.",
            reply_markup=profile_photo_kb(),
        )
        return

    if field in {"seats", "route", "time"}:
        await message.answer("Pastdagi tugmalardan tanlang.")
        return

    kwargs: dict = {}
    if field == "name":
        if len(text) < 3 or len(text) > 80:
            await message.answer("Ism 3–80 belgi bo'lsin.", reply_markup=profile_edit_nav_kb())
            return
        kwargs["full_name"] = text
    elif field == "phone":
        phone = _normalize_phone(text)
        if not phone:
            await message.answer(
                "Raqamni tugma orqali yuboring yoki +998... yozing.",
                reply_markup=profile_edit_nav_kb(with_contact=True),
            )
            return
        kwargs["phone"] = phone
    elif field == "car":
        if len(text) < 2 or len(text) > 80:
            await message.answer("Rusum 2–80 belgi.", reply_markup=profile_edit_nav_kb())
            return
        kwargs["car_model"] = text
    elif field == "color":
        if len(text) < 2 or len(text) > 40:
            await message.answer("Rang 2–40 belgi.", reply_markup=profile_edit_nav_kb())
            return
        kwargs["car_color"] = text
    elif field == "plate":
        number = _normalize_plate(text)
        if not number:
            await message.answer(
                "Raqam formati noto'g'ri. Qayta yozing.",
                reply_markup=profile_edit_nav_kb(),
            )
            return
        kwargs["car_number"] = number
    else:
        await message.answer("Noma'lum maydon. Profilni qayta oching.")
        await state.clear()
        return

    await update_driver_fields(session, user.id, **kwargs)
    await session.commit()
    await _profile_saved(message, state, session, user.id)


# Eski pdep callback — yangi prof:time ga yo'naltirish
@router.callback_query(F.data == "pdep:edit")
async def profile_dep_edit_legacy(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    callback.data = "prof:time"
    await profile_edit_start(callback, state, session)


@router.message(F.text == BTN_DRIVER_GROUPS)
async def on_driver_groups(message: Message, session: AsyncSession) -> None:
    user = message.from_user
    if user is None:
        return
    driver = await get_driver(session, user.id)
    if driver is None or not driver.is_legacy_or_approved():
        await message.answer("Avval haydovchi bo'ling.", reply_markup=main_menu_kb())
        return
    links = await create_driver_invite_links(message.bot)
    await message.answer(
        f"⭐ Asosiy: <b>{settings.primary_group_title}</b>\n"
        f"{settings.primary_group_invite}",
        reply_markup=group_invite_kb(links),
    )


@router.message(F.text == BTN_PASSENGER_MENU)
async def on_passenger_menu(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Yo'lovchi menyusi:", reply_markup=main_menu_kb())


# ----- Yetishmagan maydonlar -----


@router.message(DriverMissing.collecting, F.contact)
async def missing_contact(message: Message, state: FSMContext, session: AsyncSession) -> None:
    user = message.from_user
    if user is None:
        return
    data = await state.get_data()
    if data.get("current_missing") != "phone":
        await message.answer("Hozir telefon kutilmayapti.")
        return
    if message.contact and message.contact.user_id and message.contact.user_id != user.id:
        await message.answer("Faqat o'z raqamingizni yuboring.", reply_markup=contact_kb())
        return
    phone = _normalize_phone(message.contact.phone_number if message.contact else "")
    if not phone:
        await message.answer("Raqam o'qilmadi. Qayta yuboring.", reply_markup=contact_kb())
        return
    await update_driver_fields(session, user.id, phone=phone)
    await session.commit()
    queue = list(data.get("missing_queue") or [])
    if queue and queue[0] == "phone":
        queue.pop(0)
    await state.update_data(missing_queue=queue, current_missing=None)
    if not await _ask_next_missing(message, state):
        await _finish_missing_flow(message, state, session)


@router.message(DriverMissing.collecting, F.photo)
async def missing_photo(message: Message, state: FSMContext, session: AsyncSession) -> None:
    user = message.from_user
    if user is None:
        return
    data = await state.get_data()
    if data.get("current_missing") != "photo_file_id":
        await message.answer("Hozir rasm kutilmayapti. Matn yuboring.")
        return
    photo = message.photo[-1]
    await update_driver_fields(session, user.id, photo_file_id=photo.file_id)
    await session.commit()
    queue = list(data.get("missing_queue") or [])
    if queue and queue[0] == "photo_file_id":
        queue.pop(0)
    await state.update_data(missing_queue=queue, current_missing=None)
    if not await _ask_next_missing(message, state):
        await _finish_missing_flow(message, state, session)


@router.message(DriverMissing.collecting, F.text)
async def missing_text(message: Message, state: FSMContext, session: AsyncSession) -> None:
    user = message.from_user
    if user is None:
        return
    text = (message.text or "").strip()
    if text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=_panel_kb(user.id))
        return

    data = await state.get_data()
    field = data.get("current_missing")
    queue = list(data.get("missing_queue") or [])
    optional = bool(data.get("missing_optional"))

    if text == BTN_SKIP:
        if field in {"phone", "car_model", "car_number"}:
            await message.answer("Bu maydon majburiy — o'tkazib bo'lmaydi.")
            return
        if field not in {"car_color", "seats_count", "photo_file_id"} and not optional:
            await message.answer("Bu maydonni o'tkazib bo'lmaydi.")
            return
        if queue:
            queue.pop(0)
        await state.update_data(missing_queue=queue, current_missing=None)
        if not await _ask_next_missing(message, state):
            await _finish_missing_flow(message, state, session)
        return

    if not field:
        if not await _ask_next_missing(message, state):
            await _finish_missing_flow(message, state, session)
        return

    kwargs: dict = {}
    if field == "phone":
        phone = _normalize_phone(text)
        if not phone:
            await message.answer(
                "Raqamni tugma orqali yuboring yoki +998... yozing.",
                reply_markup=contact_kb(),
            )
            return
        kwargs["phone"] = phone
    elif field == "car_model":
        if len(text) < 2 or len(text) > 80:
            await message.answer("Rusum 2–80 belgi orasida bo'lsin.")
            return
        kwargs["car_model"] = text
    elif field == "car_number":
        number = _normalize_plate(text)
        if not number:
            await message.answer("Raqam formati noto'g'ri. Qayta yozing.")
            return
        kwargs["car_number"] = number
    elif field == "car_color":
        if len(text) < 2 or len(text) > 40:
            await message.answer("Rang 2–40 belgi bo'lsin yoki o'tkazib yuboring.")
            return
        kwargs["car_color"] = text
    elif field == "seats_count":
        if not text.isdigit() or not (1 <= int(text) <= 8):
            await message.answer("1–8 orasidagi son yozing yoki o'tkazib yuboring.")
            return
        kwargs["seats_count"] = int(text)
    elif field == "photo_file_id":
        await message.answer("Rasm yuboring yoki «O'tkazib yuborish»ni bosing.", reply_markup=skip_kb())
        return
    else:
        await message.answer("Noma'lum maydon.")
        return

    await update_driver_fields(session, user.id, **kwargs)
    await session.commit()
    if queue and queue[0] == field:
        queue.pop(0)
    await state.update_data(missing_queue=queue, current_missing=None)
    if not await _ask_next_missing(message, state):
        await _finish_missing_flow(message, state, session)


# ----- Yangi haydovchi to'liq ariza -----


@router.message(DriverReg.name, F.text)
async def driver_name(message: Message, state: FSMContext) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    raw_name = (message.text or "").strip()
    data = await state.get_data()
    suggested = str(data.get("suggested_name") or "").strip()
    if suggested and raw_name == f"Ha, {suggested}"[:64]:
        name = suggested
    else:
        name = raw_name
    if len(name) < 3 or len(name) > 80:
        await message.answer("Ism 3–80 belgi orasida bo'lsin.")
        return
    await state.update_data(full_name=name)
    await state.set_state(DriverReg.phone)
    await message.answer("Telefon raqamingizni yuboring:", reply_markup=contact_kb())


@router.message(DriverReg.phone, F.contact)
async def driver_phone_contact(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if user is None:
        return
    if message.contact and message.contact.user_id and message.contact.user_id != user.id:
        await message.answer("Faqat o'z raqamingizni yuboring.", reply_markup=contact_kb())
        return
    phone = _normalize_phone(message.contact.phone_number if message.contact else "")
    if not phone:
        await message.answer("Raqam o'qilmadi.", reply_markup=contact_kb())
        return
    await state.update_data(phone=phone)
    await state.set_state(DriverReg.car_model)
    await message.answer(
        "Mashina rusumini yozing (masalan: <i>Nexia 3</i>, <i>Cobalt</i>):",
        reply_markup=cancel_kb(),
    )


@router.message(DriverReg.phone, F.text)
async def driver_phone_text(message: Message, state: FSMContext) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    phone = _normalize_phone(message.text or "")
    if not phone:
        await message.answer("Raqamni tugma orqali yuboring.", reply_markup=contact_kb())
        return
    await state.update_data(phone=phone)
    await state.set_state(DriverReg.car_model)
    await message.answer(
        "Mashina rusumini yozing (masalan: <i>Nexia 3</i>, <i>Cobalt</i>):",
        reply_markup=cancel_kb(),
    )


@router.message(DriverReg.car_model, F.text)
async def driver_car_model(message: Message, state: FSMContext) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    model = (message.text or "").strip()
    if len(model) < 2 or len(model) > 80:
        await message.answer("Rusum 2–80 belgi orasida bo'lsin.")
        return
    await state.update_data(car_model=model)
    await state.set_state(DriverReg.car_number)
    await message.answer("Davlat raqamini yozing (masalan: <i>40 A 123 BA</i>):")


@router.message(DriverReg.car_number, F.text)
async def driver_car_number(message: Message, state: FSMContext) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    number = _normalize_plate(message.text or "")
    if not number:
        await message.answer("Raqam formati noto'g'ri. Qayta yozing.")
        return
    await state.update_data(car_number=number)
    await state.set_state(DriverReg.car_color)
    await message.answer(
        "Mashina rangini yozing (ixtiyoriy):",
        reply_markup=skip_kb(),
    )


@router.message(DriverReg.car_color, F.text)
async def driver_car_color(message: Message, state: FSMContext) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    if message.text != BTN_SKIP:
        color = (message.text or "").strip()
        if len(color) < 2 or len(color) > 40:
            await message.answer("Rang 2–40 belgi yoki o'tkazib yuboring.")
            return
        await state.update_data(car_color=color)
    await state.set_state(DriverReg.seats_count)
    await message.answer(
        "O'rinlar sonini tanlang yoki o'tkazib yuboring:",
        reply_markup=driver_seats_kb(),
    )


@router.message(DriverReg.seats_count, F.text)
async def driver_seats(message: Message, state: FSMContext) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    if message.text != BTN_SKIP:
        text = (message.text or "").strip()
        if not text.isdigit() or not (1 <= int(text) <= 8):
            await message.answer(
                "1–8 yoki o'tkazib yuboring.",
                reply_markup=driver_seats_kb(),
            )
            return
        await state.update_data(seats_count=int(text))
    await state.set_state(DriverReg.photo)
    await message.answer("Mashina rasmini yuboring (ixtiyoriy):", reply_markup=skip_kb())


@router.message(DriverReg.photo, F.photo)
async def driver_photo(message: Message, state: FSMContext, session: AsyncSession) -> None:
    photo = message.photo[-1]
    await state.update_data(photo_file_id=photo.file_id)
    await _finish_new_application(message, state, session)


@router.message(DriverReg.photo, F.text)
async def driver_photo_skip(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if message.text == BTN_CANCEL:
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=main_menu_kb())
        return
    if message.text != BTN_SKIP:
        await message.answer("Rasm yuboring yoki o'tkazib yuboring.", reply_markup=skip_kb())
        return
    await _finish_new_application(message, state, session)


async def _finish_new_application(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    user = message.from_user
    if user is None:
        return
    data = await state.get_data()
    driver, is_new_app = await submit_driver_application(
        session,
        telegram_id=user.id,
        full_name=data["full_name"],
        username=user.username,
        car_model=data["car_model"],
        car_number=data["car_number"],
        phone=data["phone"],
        car_color=data.get("car_color"),
        seats_count=data.get("seats_count"),
        photo_file_id=data.get("photo_file_id"),
    )
    await session.commit()
    await state.clear()

    if driver.status == DriverStatus.BANNED.value:
        await message.answer(
            "Profilingiz bloklangan. Admin bilan bog'laning.",
            reply_markup=main_menu_kb(),
        )
        return

    if driver.is_legacy_or_approved():
        await message.answer("Ma'lumotlar yangilandi.")
        await show_driver_panel(message, driver)
        return

    await message.answer(
        "⏳ Arizangiz yuborildi. Admin tasdiqlagach haydovchi paneli ochiladi.",
        reply_markup=main_menu_kb(),
    )
    if is_new_app or driver.status == DriverStatus.PENDING.value:
        uname = f"@{driver.username}" if driver.username else "—"
        color = driver.car_color or "—"
        seats = driver.seats_count if driver.seats_count else "—"
        await notify_admins(
            message.bot,
            "🆕 <b>Yangi haydovchi arizasi</b>\n\n"
            f"👤 Ism: <b>{driver.full_name}</b>\n"
            f"🆔 Telegram ID: <code>{user.id}</code>\n"
            f"🔗 Username: {uname}\n"
            f"🚘 Mashina: {driver.car_model} · {driver.car_number}\n"
            f"🎨 Rang: {color} · O'rin: {seats}\n"
            f"📞 Telefon: <code>{driver.phone}</code>",
            reply_markup=driver_approval_kb(user.id),
        )


# ----- Xom e'lon catch-all (barcha panel/FSM handlerlardan keyin) -----


class _ActiveRawPostFilter(Filter):
    """Faqat active haydovchi + bo'sh FSM + tugma/buyruq emas — aks holda event o'tadi."""

    async def __call__(
        self,
        message: Message,
        session: AsyncSession,
        state: FSMContext,
    ) -> bool:
        if await state.get_state() is not None:
            return False
        if message.from_user is None:
            return False
        text = (message.text or "").strip()
        if text.startswith("/"):
            return False
        if text in RESERVED_PRIVATE_TEXTS:
            return False
        from bot.services.feature_flags import is_enabled

        if not is_enabled("driver_raw_post"):
            return False
        has_photo = bool(message.photo)
        body = (message.text or message.caption or "").strip()
        if not has_photo and not body:
            return False
        if not has_photo and len(body) < 3:
            return False
        driver = await get_driver(session, message.from_user.id)
        if driver is None:
            return False
        if not driver.is_legacy_or_approved() or not driver.is_access_valid():
            return False
        return True


@router.message(_ActiveRawPostFilter(), F.text | F.photo | F.caption)
async def on_raw_driver_post(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    """Lichkadagi oddiy matn / forward / rasm+caption → e'lon."""
    from bot.services.feature_flags import is_enabled

    driver = await _active_driver_or_none(message, session)
    if driver is None:
        return
    if not is_enabled("driver_raw_post"):
        await show_driver_panel(message, driver)
        return
    payload = _extract_raw_payload(message)
    if payload is None:
        return
    if not await ensure_required_or_ask(
        message,
        state,
        driver,
        resume_action="raw",
        extra_data={
            "pending_raw": {
                "text": payload.text,
                "photo_file_id": payload.photo_file_id,
            }
        },
    ):
        return
    await _offer_or_send_raw(message, state, session, driver, payload)


# ----- Buyurtma preview / olish -----


@router.callback_query(F.data.startswith("claimno:"))
async def claim_preview_no(callback: CallbackQuery, session: AsyncSession) -> None:
    del session
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer("Buyurtma olinmadi. U guruhda ochiq qoladi.")
    await callback.answer("Bekor qilindi")


@router.callback_query(F.data.startswith("claimok:"))
async def claim_preview_ok(
    callback: CallbackQuery,
    session: AsyncSession,
    event_update: Update,
) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Noto'g'ri so'rov.", show_alert=True)
        return

    from bot.handlers.group import complete_take

    text, order = await complete_take(
        callback.bot,
        session,
        order_id=order_id,
        user=user,
        telegram_update_id=event_update.update_id,
    )
    if order is None or text not in {f"✅ #{order_id} buyurtma sizga biriktirildi.", "already"}:
        await callback.answer((text or "Xatolik")[:200], show_alert=True)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        return

    passenger = order.passenger
    private_text = order.to_driver_private_text(passenger)
    kb = deal_kb(
        order.id,
        taken=True,
        phone=order.phone,
        passenger_id=passenger.telegram_id if passenger else None,
        passenger_username=passenger.username if passenger else None,
    )
    fallback_kb = deal_kb(
        order.id,
        taken=True,
        phone=order.phone,
    )

    async def _show_taken(markup) -> None:
        if callback.message.photo:
            await callback.message.edit_caption(
                caption=private_text[:1024],
                reply_markup=markup,
            )
        else:
            await callback.message.edit_text(private_text, reply_markup=markup)

    try:
        await _show_taken(kb)
    except TelegramBadRequest as exc:
        blocked = "BUTTON_USER" in str(exc).upper() or "USER_PRIVACY" in str(exc).upper()
        retry_kb = fallback_kb if blocked else kb
        try:
            await callback.message.edit_reply_markup(reply_markup=retry_kb)
        except TelegramBadRequest:
            try:
                await callback.message.answer(private_text, reply_markup=retry_kb)
            except TelegramBadRequest:
                await callback.message.answer(private_text, reply_markup=fallback_kb)
    if text != "already":
        await callback.message.answer(text)
        await callback.answer("Olindi")
    else:
        await callback.answer("Allaqachon sizniki")


@router.callback_query(F.data == "drvresub:edit")
async def rejected_resubmit_edit(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    user = callback.from_user
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await _start_full_registration(
        callback.message,
        state,
        prefill_name=user.full_name if user else None,
    )
    await callback.answer()


@router.callback_query(F.data == "drvresub:ok")
async def rejected_resubmit_ok(
    callback: CallbackQuery,
    session: AsyncSession,
) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer()
        return
    driver = await get_driver(session, user.id)
    if driver is None or driver.status != DriverStatus.REJECTED.value:
        await callback.answer("Ariza topilmadi.", show_alert=True)
        return
    if driver.missing_required_fields() or len((driver.full_name or "").strip()) < 3:
        await callback.answer("Ma'lumotlar to'liq emas. Qayta to'ldiring.", show_alert=True)
        return
    driver, is_new_app = await submit_driver_application(
        session,
        telegram_id=user.id,
        full_name=driver.full_name,
        username=user.username,
        car_model=driver.car_model,
        car_number=driver.car_number,
        phone=driver.phone,
        car_color=driver.car_color,
        seats_count=driver.seats_count,
        photo_file_id=driver.photo_file_id,
    )
    await session.commit()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer(
        "⏳ Arizangiz qayta yuborildi. Admin tasdiqlagach haydovchi paneli ochiladi.",
        reply_markup=main_menu_kb(),
    )
    if is_new_app or driver.status == DriverStatus.PENDING.value:
        uname = f"@{driver.username}" if driver.username else "—"
        await notify_admins(
            callback.bot,
            "🆕 <b>Qayta haydovchi arizasi</b>\n\n"
            f"👤 Ism: <b>{driver.full_name}</b>\n"
            f"🆔 Telegram ID: <code>{user.id}</code>\n"
            f"🔗 Username: {uname}\n"
            f"🚘 Mashina: {driver.car_model} · {driver.car_number}\n"
            f"📞 Telefon: <code>{driver.phone}</code>",
            reply_markup=driver_approval_kb(user.id),
        )
    await callback.answer("Yuborildi")


# ----- Deal callbacks (eski oqim) -----


@router.callback_query(F.data.startswith("deal_ok:"))
async def deal_ok(
    callback: CallbackQuery,
    session: AsyncSession,
    event_update: Update,
) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Noto'g'ri so'rov.", show_alert=True)
        return

    already = False
    existing = await get_order(session, order_id)
    if (
        existing is not None
        and existing.driver_id == user.id
        and existing.status == OrderStatus.CONFIRMED.value
    ):
        already = True
        order = existing
    else:
        order = await confirm_deal(session, order_id, user.id)
    if order is None:
        await callback.answer(
            "Bu buyurtmani tasdiqlay olmaysiz (3 daqiqlik vaqt tugagan bo'lishi mumkin).",
            show_alert=True,
        )
        return
    if already:
        await callback.answer("Allaqachon tasdiqlangan.")
        return

    await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=user.id,
        action=ORDER_EVENT_SUCCESS,
        telegram_update_id=event_update.update_id,
    )
    await session.commit()

    driver = await get_driver(session, user.id)
    name = driver.full_name if driver else user.full_name
    await edit_group_card(callback.bot, order, order.to_confirmed_group_text(name), reply_markup=None)

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer(f"✅ #{order.id} tasdiqlandi. Oq yo'l!")

    try:
        await callback.bot.send_message(
            order.passenger_id,
            f"✅ #{order.id} buyurtmangiz tasdiqlandi. Haydovchi siz bilan kelishdi. Oq yo'l!",
        )
    except TelegramForbiddenError:
        pass
    await callback.answer("Tasdiqlandi.")


@router.callback_query(F.data.startswith("deal_cancel:"))
async def deal_cancel(callback: CallbackQuery, session: AsyncSession) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Noto'g'ri so'rov.", show_alert=True)
        return

    order = await get_order(session, order_id)
    if (
        order is None
        or order.driver_id != user.id
        or order.status
        not in {OrderStatus.ACCEPTED.value, OrderStatus.CONFIRMED.value}
    ):
        await callback.answer(
            "Bekor qilish mumkin emas. Buyurtma allaqachon yopilgan yoki boshqa haydovchida.",
            show_alert=True,
        )
        return

    try:
        await callback.message.edit_reply_markup(reply_markup=cancel_reason_kb(order_id))
    except TelegramBadRequest:
        await callback.message.answer("Sababni tanlang:", reply_markup=cancel_reason_kb(order_id))
    await callback.answer()


@router.callback_query(F.data.startswith("creason:"))
async def cancel_reason(callback: CallbackQuery, session: AsyncSession) -> None:
    user = callback.from_user
    if user is None or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer("Noto'g'ri so'rov.", show_alert=True)
        return
    try:
        order_id = int(parts[1])
    except ValueError:
        await callback.answer("Noto'g'ri so'rov.", show_alert=True)
        return
    reason = parts[2]
    if reason not in CANCEL_REASON_LABELS:
        await callback.answer("Noto'g'ri sabab.", show_alert=True)
        return

    order = await cancel_deal_and_reopen(session, order_id, user.id, reason)
    if order is None:
        await callback.answer("Bu buyurtmani bekor qila olmaysiz.", show_alert=True)
        return

    await edit_group_card(
        callback.bot,
        order,
        order.to_group_text(reactivated=True),
        reply_markup=claim_kb(order.id),
    )
    from bot.database.db_requests import set_group_posts

    await set_group_posts(session, order.id, order.posts_map())
    await session.commit()

    try:
        await callback.message.edit_text(
            f"❌ #{order.id} bekor qilindi ({CANCEL_REASON_LABELS[reason]}).\n"
            "Bu buyurtmani qayta ololmaysiz. Guruhga qayta e'lon qilindi."
        )
    except TelegramBadRequest:
        await callback.message.answer(
            f"❌ #{order.id} bekor qilindi. Qayta e'lon guruhda."
        )

    try:
        await callback.bot.send_message(
            order.passenger_id,
            "Buyurtmangiz qayta shofyorlar guruhiga chiqarildi. "
            "Tez orada boshqa haydovchi chiqadi.",
        )
    except TelegramForbiddenError:
        pass
    await callback.answer("Buyurtma qayta faollashtirildi.")
