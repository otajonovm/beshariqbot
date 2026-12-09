"""Asosiy guruhdagi karta.

Forward ishlatilmaydi: foydalanuvchi forwardni yopgan bo'lsa haydovchi ismni
va profilni ko'rmaydi. Karta ism, telefon va yozish tugmasini o'zi saqlaydi.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

_USERNAME = re.compile(r"[A-Za-z0-9_]{5,32}")
try:
    TASHKENT_TZ = ZoneInfo("Asia/Tashkent")
except ZoneInfoNotFoundError:
    TASHKENT_TZ = timezone(timedelta(hours=5))


@dataclass(slots=True)
class RelayCard:
    user_id: int
    full_name: str
    username: str | None
    chat_id: int
    chat_title: str
    chat_username: str | None
    message_id: int
    body: str
    phones: list[str]
    hide_origin: bool = False
    sent_at: datetime | None = None


def contact_url(user_id: int, username: str | None) -> str:
    if username and _USERNAME.fullmatch(username):
        return f"https://t.me/{username}"
    return f"tg://user?id={user_id}"


def message_url(chat_id: int, message_id: int, username: str | None) -> str | None:
    if username and _USERNAME.fullmatch(username):
        return f"https://t.me/{username}/{message_id}"
    raw = str(chat_id)
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{message_id}"
    return None


def format_tashkent_time(dt: datetime | None) -> str:
    """Asia/Tashkent vaqt zonasida 'DD.MM.YYYY HH:MM' formati."""
    if dt is None:
        local = datetime.now(TASHKENT_TZ)
    else:
        aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
        local = aware.astimezone(TASHKENT_TZ)
    return local.strftime("%d.%m.%Y %H:%M")


def render(card: RelayCard) -> tuple[str, InlineKeyboardMarkup]:
    name = html.escape((card.full_name or "").strip() or "Yo'lovchi", quote=False)
    username = card.username if card.username and _USERNAME.fullmatch(card.username) else None
    profile_url = contact_url(card.user_id, username)
    user_html = f'<a href="{html.escape(profile_url, quote=True)}">{name}</a>'
    if username:
        user_html += f" (@{html.escape(username, quote=False)})"
    lines = [
        "🚕 <b>Yangi buyurtma</b>",
        f"👤 {user_html}",
    ]
    if card.phones:
        phones = ", ".join(f"<code>{html.escape(phone, quote=False)}</code>" for phone in card.phones)
        lines.append(f"📱 {phones}")
    title = html.escape((card.chat_title or "").strip() or "Guruh", quote=False)
    lines.append(f"📍 Guruh: {title}")
    lines.append(f"🕒 {format_tashkent_time(card.sent_at)}")
    body = html.escape(card.body.strip(), quote=False)
    if len(body) > 3500:
        body = body[:3500] + "…"
    lines.append(f"💬 {body}")

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✉️ Lichkaga yozish",
                url=profile_url,
                style="success",
            )
        ]
    ]
    if not card.hide_origin:
        origin = message_url(card.chat_id, card.message_id, card.chat_username)
        if origin:
            rows.append(
                [InlineKeyboardButton(text="🔗 Asl xabar", url=origin, style="primary")]
            )
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    return "\n".join(lines), markup
