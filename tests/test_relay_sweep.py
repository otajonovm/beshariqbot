"""Sweep va relay: adashmay o'chirish, haydovchi/admin/bot/servis/edit himoyasi, kartochka."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage, SendMessage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.models import Base, Driver, DriverStatus
from bot.relay import policy, service
from bot.relay.admins import admin_cache
from bot.relay.drivers import DriverCache, driver_cache
from bot.relay.middleware import RelayMiddleware

GROUP = -1003189462638
MAIN = -1003956911813
BOT_ID = 777001
PASSENGER_TEXT = "Beshariqdan Toshkentga ketamiz 2 kishimiz, taksi kerak +998901112233"


def _msg(
    text: str | None = PASSENGER_TEXT,
    *,
    message_id: int = 500,
    user_id: int = 111,
    full_name: str = "Ali",
    username: str | None = "ali_pass",
    is_bot: bool = False,
    reply: bool = False,
    sender_chat: object | None = None,
    chat_id: int = GROUP,
    edit_date: datetime | None = None,
    new_chat_members: list[object] | None = None,
    left_chat_member: object | None = None,
    pinned_message: object | None = None,
    date: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        message_id=message_id,
        message_thread_id=None,
        is_topic_message=False,
        text=text,
        caption=None,
        contact=None,
        location=None,
        photo=None,
        video=None,
        voice=None,
        audio=None,
        video_note=None,
        document=None,
        sticker=None,
        animation=None,
        edit_date=edit_date,
        date=date or datetime(2026, 11, 30, 10, 0, tzinfo=UTC),
        sender_chat=sender_chat,
        new_chat_members=new_chat_members,
        left_chat_member=left_chat_member,
        pinned_message=pinned_message,
        reply_to_message=SimpleNamespace(message_id=1, forum_topic_created=None)
        if reply
        else None,
        chat=SimpleNamespace(id=chat_id, type="supergroup", title="Beshariq Guruh", username=None),
        from_user=SimpleNamespace(
            id=user_id, is_bot=is_bot, full_name=full_name, username=username
        ),
    )


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch):
    policy.clear()
    admin_cache.invalidate(GROUP)
    admin_cache.mark(GROUP, 999, True)
    admin_cache.mark(GROUP, 111, False)
    admin_cache.mark(GROUP, 222, False)
    admin_cache.mark(GROUP, 333, False)
    driver_cache.load([333])  # 333 = DB'dagi ro'yxatdan o'tgan haydovchi
    monkeypatch.setattr(service.app_settings, "resolved_main_group_id", lambda: MAIN)
    monkeypatch.setattr(service, "save_hit", AsyncMock())
    monkeypatch.setattr(service, "_persist_cannot_delete", AsyncMock())
    monkeypatch.setattr(service.settings, "sweep_notice", False)
    service.dedup = service.Dedup()
    yield
    policy.clear()
    driver_cache.clear()


def _bot() -> SimpleNamespace:
    return SimpleNamespace(
        id=BOT_ID,
        delete_message=AsyncMock(return_value=True),
        send_message=AsyncMock(),
        copy_message=AsyncMock(),
    )


def _row(**kw):
    base = dict(
        chat_id=GROUP,
        approved=True,
        is_main=False,
        chat_type="supergroup",
        flag_relay_source=True,
        flag_delete_original=True,
        can_delete=True,
    )
    base.update(kw)
    return SimpleNamespace(**base)


async def test_passenger_sent_then_deleted_with_full_card(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    order: list[str] = []
    sent = AsyncMock(side_effect=lambda *a, **k: order.append("send"))
    monkeypatch.setattr(service, "_send_relay_card", sent)
    bot = _bot()
    bot.delete_message = AsyncMock(side_effect=lambda *a, **k: order.append("delete") or True)

    assert await service.sweep_message(_msg(), bot) is True
    assert order == ["send", "delete"]
    assert sent.await_args.args[1] == MAIN
    card_text = sent.await_args.args[2]
    markup = sent.await_args.args[3]
    assert '<a href="https://t.me/ali_pass">Ali</a>' in card_text
    assert "📱 <code>+998901112233</code>" in card_text
    assert "📍 Guruh: Beshariq Guruh" in card_text
    assert "🕒 30.11.2026 15:00" in card_text
    assert "💬 Beshariqdan Toshkentga" in card_text
    btn = markup.inline_keyboard[0][0]
    assert btn.text == "✉️ Lichkaga yozish"
    assert btn.url == "https://t.me/ali_pass"


async def test_passenger_without_username_uses_tg_user_link_and_privacy_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy.put(_row())
    bot = _bot()
    calls: list[dict] = []

    async def fake_send(_bot, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise TelegramBadRequest(
                SendMessage(chat_id=MAIN, text="x"),
                "Bad Request: BUTTON_USER_PRIVACY_RESTRICTED",
            )
        return SimpleNamespace(message_id=901)

    monkeypatch.setattr(service.outbound, "send", fake_send)

    msg = _msg(username=None, full_name="Sardor <Bek>")
    assert await service.sweep_message(msg, bot) is True
    assert len(calls) == 2
    assert '<a href="tg://user?id=111">Sardor &lt;Bek&gt;</a>' in calls[0]["text"]
    assert calls[0]["reply_markup"].inline_keyboard[0][0].url == "tg://user?id=111"
    # Fallback: privacy xatosida tugmasiz karta baribir yuboriladi va asl xabar o'chiriladi
    assert calls[1]["reply_markup"] is None
    bot.delete_message.assert_awaited_once_with(GROUP, 500)


async def test_not_deleted_when_publish_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    monkeypatch.setattr(service, "_send_relay_card", AsyncMock(side_effect=RuntimeError("net")))
    monkeypatch.setattr(service, "_alert", AsyncMock())
    bot = _bot()

    assert await service.sweep_message(_msg(), bot) is True
    bot.delete_message.assert_not_awaited()


async def test_registered_driver_never_deleted_or_relayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """DB'dagi ro'yxatdan o'tgan haydovchi yo'lovchiga o'xshash matn yozsa ham tegilmaydi."""
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()

    # Sweep yo'lida
    assert await service.sweep_message(_msg(user_id=333), bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()

    # Oddiy relay yo'lida (delete flag o'chiq)
    policy.put(_row(flag_delete_original=False))
    await service.relay_message(_msg(user_id=333, message_id=501), bot)
    send.assert_not_awaited()


async def test_admin_message_untouched_in_sweep_and_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()

    assert await service.sweep_message(_msg(user_id=999), bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()

    policy.put(_row(flag_delete_original=False))
    await service.relay_message(_msg(user_id=999, message_id=502), bot)
    send.assert_not_awaited()


async def test_bot_own_and_other_bot_messages_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()

    # Botning o'z xabari (avto-e'lon / reklama)
    assert await service.sweep_message(_msg(user_id=BOT_ID, is_bot=True), bot) is True
    # Boshqa bot xabari
    assert await service.sweep_message(_msg(user_id=888002, is_bot=True), bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()


async def test_service_messages_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()

    joined = _msg(text=None, new_chat_members=[SimpleNamespace(id=555)])
    left = _msg(text=None, left_chat_member=SimpleNamespace(id=555))
    pinned = _msg(text=None, pinned_message=SimpleNamespace(message_id=10))
    for srv in (joined, left, pinned):
        assert await service.sweep_message(srv, bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()


async def test_edited_message_not_relayed_or_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()

    edited = _msg(edit_date=datetime(2026, 11, 30, 10, 5, tzinfo=UTC))
    assert await service.sweep_message(edited, bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()

    # Middleware darajasida ham edited_message o'tmaydi
    mw = RelayMiddleware()
    relay_mock = AsyncMock()
    monkeypatch.setattr("bot.relay.middleware.relay_message", relay_mock)
    from aiogram.types import Update

    fake_update = SimpleNamespace(message=None, edited_message=edited)
    # Real Update emas — isinstance(event, Update) False, chaqirilmaydi
    await mw(AsyncMock(), fake_update, {"bot": bot})
    relay_mock.assert_not_awaited()

    real_edited_update = Update.model_construct(update_id=1, message=None, edited_message=edited)
    await mw(AsyncMock(), real_edited_update, {"bot": bot})
    relay_mock.assert_not_awaited()


async def test_duplicate_message_relayed_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()

    assert await service.sweep_message(_msg(message_id=600), bot) is True
    # Aynan o'sha message_id qayta kelsa — qayta yuborilmaydi
    assert await service.sweep_message(_msg(message_id=600), bot) is True
    # Xuddi shu odam o'sha matnni qayta yozsa (message_id=601) — dublikat, qayta yuborilmaydi
    assert await service.sweep_message(_msg(message_id=601), bot) is True

    assert send.await_count == 1
    assert bot.delete_message.await_count == 1


async def test_driver_ad_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()
    text = "Toshkentga ketyapman 3 ta joy bor, Nexia, narx 150 ming, tel 901234567"
    assert await service.sweep_message(_msg(text), bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()


async def test_reply_to_other_message_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()
    assert await service.sweep_message(_msg(reply=True), bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()


async def test_channel_sender_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    policy.put(_row())
    send = AsyncMock()
    monkeypatch.setattr(service, "_send_relay_card", send)
    bot = _bot()
    sender = SimpleNamespace(id=-100777)
    assert await service.sweep_message(_msg(sender_chat=sender), bot) is True
    send.assert_not_awaited()
    bot.delete_message.assert_not_awaited()


async def test_flag_off_not_sweep() -> None:
    policy.put(_row(flag_delete_original=False))
    assert await service.sweep_message(_msg(), _bot()) is False


async def test_no_delete_right_skips_and_warns_admin_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy.put(_row(can_delete=False))
    warned = AsyncMock()
    monkeypatch.setattr(service, "notify_admins", warned)
    bot = _bot()

    assert await service.sweep_message(_msg(), bot) is False
    assert await service.sweep_message(_msg(message_id=501, user_id=222), bot) is False
    await asyncio.sleep(0)
    assert warned.await_count == 1
    bot.delete_message.assert_not_awaited()


async def test_main_group_never_swept() -> None:
    policy.put(_row(chat_id=MAIN, is_main=True))
    assert await service.sweep_message(_msg(chat_id=MAIN), _bot()) is False


async def test_delete_forbidden_marks_cannot_delete_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy.put(_row())
    monkeypatch.setattr(service, "_send_relay_card", AsyncMock())
    warned = AsyncMock()
    monkeypatch.setattr(service, "notify_admins", warned)
    bot = _bot()
    bot.delete_message = AsyncMock(
        side_effect=TelegramBadRequest(
            DeleteMessage(chat_id=GROUP, message_id=500),
            "Bad Request: not enough rights to delete a message",
        )
    )
    await service.sweep_message(_msg(), bot)
    await asyncio.sleep(0)
    assert policy.get(GROUP).can_delete is False
    assert policy.can_delete_here(GROUP) is False
    # Keyingi xabar — sweep o'tkazib yuboriladi va admin qayta bezovta qilinmaydi
    assert await service.sweep_message(_msg(message_id=501, user_id=222), bot) is False
    await asyncio.sleep(0)
    assert warned.await_count == 1


def test_relay_flag_and_legacy() -> None:
    assert policy.relay_enabled(GROUP) is None  # kesh yo'q → config
    policy.put(_row(flag_relay_source=False))
    assert policy.relay_enabled(GROUP) is False
    policy.put(_row(chat_type="channel"))
    assert policy.relay_enabled(GROUP) is False


def test_legacy_sweep_when_no_policy_and_mark_cannot_delete() -> None:
    assert policy.sweep_enabled(GROUP, {GROUP}) is True
    assert policy.sweep_enabled(-5, {GROUP}) is False
    assert policy.can_delete_here(GROUP) is True
    policy.mark_cannot_delete(GROUP)
    assert policy.can_delete_here(GROUP) is False


async def test_driver_cache_loads_active_and_excludes_deleted_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker() as session:
        session.add_all(
            [
                Driver(
                    telegram_id=1001,
                    full_name="Faol Haydovchi",
                    car_model="Cobalt",
                    car_number="40A111AA",
                    phone="+998901111111",
                    status=DriverStatus.ACTIVE.value,
                ),
                Driver(
                    telegram_id=1002,
                    full_name="Kutilayotgan",
                    car_model="Gentra",
                    car_number="40B222BB",
                    phone="+998902222222",
                    status=DriverStatus.PENDING.value,
                ),
                Driver(
                    telegram_id=1003,
                    full_name="Rad etilgan",
                    car_model="Nexia",
                    car_number="40C333CC",
                    phone="+998903333333",
                    status=DriverStatus.REJECTED.value,
                ),
                Driver(
                    telegram_id=1004,
                    full_name="O'chirilgan",
                    car_model="Spark",
                    car_number="40D444DD",
                    phone="+998904444444",
                    status=DriverStatus.DELETED.value,
                    deleted_at=datetime.now(UTC),
                ),
            ]
        )
        await session.commit()

    monkeypatch.setattr("bot.relay.drivers.async_session_maker", maker)
    cache = DriverCache(ttl=60.0)
    assert await cache.is_driver(1001) is True
    assert await cache.is_driver(1002) is True
    assert await cache.is_driver(1003) is False
    assert await cache.is_driver(1004) is False
    assert await cache.is_driver(9999) is False

    await engine.dispose()
