"""Buyurtma claim: deep-link, idempotentlik va parallel haydovchilar."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, Update
from aiogram.types import User as TgUser
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.database.db_requests import claim_order, create_order, upsert_user
from bot.database.models import (
    Base,
    Driver,
    DriverStatus,
    Order,
    OrderStatus,
    OrderType,
)
from bot.handlers.group import process_claim
from bot.handlers.start import cmd_start
from bot.keyboards.default_kb import main_menu_kb
from bot.keyboards.inline_kb import admin_menu_kb, claim_kb
from bot.services.claim_guard import (
    parse_claim_payload,
    remember_update,
    reset_claim_guard,
)


@pytest.fixture(autouse=True)
def _reset_guard():
    reset_claim_guard()
    yield
    reset_claim_guard()


@pytest.fixture
async def session_maker(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'claim.db'}",
        connect_args={"timeout": 30},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragma(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest.fixture
async def session(session_maker):
    async with session_maker() as sess:
        yield sess


class StubBot:
    def __init__(self, *, privacy_fail: bool = False, db_fail: bool = False) -> None:
        self.sent: list[dict] = []
        self.privacy_fail = privacy_fail
        self.db_fail = db_fail
        self._mid = 10

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        if self.privacy_fail and reply_markup is not None:
            urls = [
                btn.url or ""
                for row in reply_markup.inline_keyboard
                for btn in row
            ]
            if any(url.startswith("tg://user?id=") for url in urls):
                raise TelegramBadRequest(
                    method=SendMessage(chat_id=chat_id, text=text),
                    message="Bad Request: BUTTON_USER_PRIVACY_RESTRICTED",
                )
        self._mid += 1
        self.sent.append(
            {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
        )
        return SimpleNamespace(message_id=self._mid, reply_markup=reply_markup)

    async def send_contact(self, **kwargs):
        self.sent.append({"contact": True, **kwargs})
        return SimpleNamespace(message_id=99)

    async def edit_message_text(self, **kwargs):
        return None

    async def edit_message_caption(self, **kwargs):
        return None

    async def edit_message_reply_markup(self, **kwargs):
        return None


class FakeState:
    def __init__(self) -> None:
        self.cleared = False
        self.data: dict = {}

    async def clear(self) -> None:
        self.cleared = True

    async def update_data(self, **kwargs) -> None:
        self.data.update(kwargs)


class FakeMessage:
    def __init__(self, user_id: int, text: str, bot: StubBot) -> None:
        self.from_user = TgUser(id=user_id, is_bot=False, first_name="Ali")
        self.text = text
        self.chat = Chat(id=user_id, type="private")
        self.bot = bot
        self.answers: list[str] = []

    async def answer(self, text, reply_markup=None, **kwargs):
        self.answers.append(text)
        return SimpleNamespace(message_id=1)


async def _seed_order(
    session: AsyncSession,
    *,
    passenger_id: int = 501,
    username: str | None = "mijoz_user",
    full_name: str = "Mijoz",
    status: str = OrderStatus.PENDING.value,
) -> Order:
    await upsert_user(session, passenger_id, full_name, username, phone="+998901112233")
    order = await create_order(
        session,
        order_type=OrderType.TAXI.value,
        passenger_id=passenger_id,
        direction="beshariq_tashkent",
        phone="+998901112233",
    )
    order.status = status
    await session.commit()
    await session.refresh(order)
    return order


def test_claim_payload_parser():
    assert parse_claim_payload("claim_42") == 42
    assert parse_claim_payload("claim_") is None
    assert parse_claim_payload("claim_abc") is None
    assert parse_claim_payload("order") is None
    assert parse_claim_payload("claim_0") is None
    kb = claim_kb(42)
    assert kb.inline_keyboard[0][0].url.endswith("start=claim_42")


def test_duplicate_update_id_detected():
    assert remember_update(1001) is True
    assert remember_update(1001) is False
    assert remember_update(1002) is True


@pytest.mark.asyncio
async def test_plain_start_opens_menu(session):
    bot = StubBot()
    message = FakeMessage(77, "/start", bot)
    await cmd_start(
        message,  # type: ignore[arg-type]
        FakeState(),  # type: ignore[arg-type]
        session,
        SimpleNamespace(args=None),
    )
    assert message.answers
    assert any("Yo'nalishni tanlang" in text or "Assalomu alaykum" in text for text in message.answers)
    assert not any("Buyurtma sizniki" in (item.get("text") or "") for item in bot.sent)


@pytest.mark.asyncio
async def test_valid_payload_finds_order(session):
    order = await _seed_order(session)
    bot = StubBot()
    user = TgUser(id=9001, is_bot=False, first_name="Haydovchi")
    text = await process_claim(bot, session, order_id=order.id, user=user, payload=f"claim_{order.id}")
    assert "sizniki" in text
    assert any("Buyurtma sizniki" in (item.get("text") or "") for item in bot.sent)
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.status == OrderStatus.ACCEPTED.value
    assert fresh.driver_id == 9001


@pytest.mark.asyncio
async def test_invalid_payload_returns_error(session):
    bot = StubBot()
    message = FakeMessage(77, "/start claim_abc", bot)
    await cmd_start(
        message,  # type: ignore[arg-type]
        FakeState(),  # type: ignore[arg-type]
        session,
        SimpleNamespace(args="claim_abc"),
    )
    assert any("Noto'g'ri buyurtma havolasi" in text for text in message.answers)
    assert bot.sent == []


@pytest.mark.asyncio
async def test_same_payload_ten_times_assigns_once(session):
    order = await _seed_order(session)
    bot = StubBot()
    user = TgUser(id=9002, is_bot=False, first_name="Haydovchi")
    results = []
    for _ in range(10):
        results.append(
            await process_claim(
                bot, session, order_id=order.id, user=user, payload=f"claim_{order.id}"
            )
        )
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.driver_id == 9002
    assert fresh.status == OrderStatus.ACCEPTED.value
    detail_sends = [item for item in bot.sent if "Buyurtma sizniki" in (item.get("text") or "")]
    assert len(detail_sends) == 1
    assert results[0].startswith("✅")
    assert all("allaqachon sizda" in item for item in results[1:])


@pytest.mark.asyncio
async def test_two_drivers_race_only_one_wins(session_maker):
    async with session_maker() as session:
        order = await _seed_order(session)
        order_id = order.id

    async def _claim(driver_id: int) -> str:
        async with session_maker() as sess:
            bot = StubBot()
            user = TgUser(id=driver_id, is_bot=False, first_name=f"D{driver_id}")
            return await process_claim(bot, sess, order_id=order_id, user=user)

    import asyncio

    first, second = await asyncio.gather(_claim(9101), _claim(9102))
    winners = [text for text in (first, second) if text.startswith("✅")]
    losers = [text for text in (first, second) if "boshqa haydovchi" in text]
    assert len(winners) == 1
    assert len(losers) == 1
    async with session_maker() as session:
        fresh = await session.get(Order, order_id)
        assert fresh is not None
        assert fresh.driver_id in {9101, 9102}
        assert fresh.status == OrderStatus.ACCEPTED.value


@pytest.mark.asyncio
async def test_expired_order_rejected(session):
    order = await _seed_order(session, status=OrderStatus.CANCELLED.value)
    bot = StubBot()
    user = TgUser(id=9003, is_bot=False, first_name="Haydovchi")
    text = await process_claim(bot, session, order_id=order.id, user=user)
    assert "muddati tugagan" in text
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.driver_id is None
    assert bot.sent == []


@pytest.mark.asyncio
async def test_already_taken_order_not_reassigned(session):
    order = await _seed_order(session)
    bot = StubBot()
    first = TgUser(id=9004, is_bot=False, first_name="Birinchi")
    second = TgUser(id=9005, is_bot=False, first_name="Ikkinchi")
    ok = await process_claim(bot, session, order_id=order.id, user=first)
    taken = await process_claim(bot, session, order_id=order.id, user=second)
    assert ok.startswith("✅")
    assert "boshqa haydovchi" in taken
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.driver_id == 9004


@pytest.mark.asyncio
async def test_plain_menu_and_admin_panel_still_work(session):
    bot = StubBot()
    message = FakeMessage(88, "/start", bot)
    await cmd_start(
        message,  # type: ignore[arg-type]
        FakeState(),  # type: ignore[arg-type]
        session,
        SimpleNamespace(args=""),
    )
    assert message.answers
    labels = [btn.text for row in admin_menu_kb().inline_keyboard for btn in row]
    assert "🚖 Haydovchilar" in labels
    assert main_menu_kb().keyboard


@pytest.mark.asyncio
async def test_database_down_returns_clear_error(session, monkeypatch):
    bot = StubBot()
    message = FakeMessage(77, "/start claim_1", bot)

    async def _boom(*args, **kwargs):
        from sqlalchemy.exc import OperationalError

        raise OperationalError("SELECT 1", {}, Exception("db down"))

    monkeypatch.setattr("bot.handlers.start.upsert_user", _boom)
    await cmd_start(
        message,  # type: ignore[arg-type]
        FakeState(),  # type: ignore[arg-type]
        session,
        SimpleNamespace(args="claim_1"),
    )
    assert any("Baza vaqtincha ishlamayapti" in text for text in message.answers)


@pytest.mark.asyncio
async def test_parallel_drivers_do_not_block_other_orders(session_maker):
    """Bitta buyurtma locki boshqa buyurtma claimini to'xtatmaydi."""
    from bot.services.claim_guard import order_lock

    async with session_maker() as session:
        order_a = await _seed_order(session, passenger_id=601, username="a_user")
        order_b = await _seed_order(session, passenger_id=602, username="b_user")
        id_a, id_b = order_a.id, order_b.id

    held = await order_lock(id_a)
    await held.acquire()
    try:
        async with session_maker() as sess:
            bot = StubBot()
            user = TgUser(id=9202, is_bot=False, first_name="D9202")
            text_b = await process_claim(bot, sess, order_id=id_b, user=user)
            fresh_b = await sess.get(Order, id_b)
        assert text_b.startswith("✅")
        assert fresh_b is not None
        assert fresh_b.driver_id == 9202
    finally:
        held.release()

    async with session_maker() as sess:
        bot = StubBot()
        user = TgUser(id=9201, is_bot=False, first_name="D9201")
        text_a = await process_claim(bot, sess, order_id=id_a, user=user)
        fresh_a = await sess.get(Order, id_a)
    assert text_a.startswith("✅")
    assert fresh_a is not None
    assert fresh_a.driver_id == 9201


@pytest.mark.asyncio
async def test_privacy_button_fallback_still_delivers_details(session):
    order = await _seed_order(session, username=None, full_name="Maxfiy Mijoz")
    bot = StubBot(privacy_fail=True)
    user = TgUser(id=9006, is_bot=False, first_name="Haydovchi")
    text = await process_claim(bot, session, order_id=order.id, user=user)
    assert text.startswith("✅")
    assert any("Buyurtma sizniki" in (item.get("text") or "") for item in bot.sent)
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.claim_message_id is not None


@pytest.mark.asyncio
async def test_html_in_passenger_name_does_not_break_delivery(session):
    order = await _seed_order(session, full_name="Ali <script>", username="safe_user")
    bot = StubBot()
    user = TgUser(id=9007, is_bot=False, first_name="Haydovchi")
    text = await process_claim(bot, session, order_id=order.id, user=user)
    assert text.startswith("✅")
    body = next(item["text"] for item in bot.sent if "Buyurtma sizniki" in item.get("text", ""))
    assert "<script>" not in body
    assert "Ali &lt;script&gt;" in body


class _Flow(StatesGroup):
    confirm = State()


@pytest.mark.asyncio
async def test_start_claim_wins_over_driver_fsm():
    """Haydovchi FSM da bo'lsa ham /start claim payload start handlerga yetadi."""
    from bot.handlers import start as start_module

    hits: list[str] = []
    driver = Router()
    driver.message.filter(F.chat.type == "private")

    @driver.message(_Flow.confirm, F.text)
    async def swallow(message: Message) -> None:
        hits.append(f"fsm:{message.text}")

    start_router = Router()
    start_router.message.filter(F.chat.type == "private")

    @start_router.message(start_module.CommandStart())
    async def wrapped(message: Message, command) -> None:
        hits.append(f"start:{command.args}")

    order_id = 15
    bot = Bot(token="0000000000:TEST-TEST-TOKEN-FOR-PYTEST-ONLY")
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(start_router)
    dp.include_router(driver)

    key = StorageKey(bot_id=bot.id, chat_id=9301, user_id=9301)
    await FSMContext(storage=dp.storage, key=key).set_state(_Flow.confirm)

    msg = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=9301, type="private"),
        from_user=TgUser(id=9301, is_bot=False, first_name="Haydovchi"),
        text=f"/start claim_{order_id}",
    )
    await dp.feed_update(bot, Update(update_id=77, message=msg))
    await bot.session.close()
    assert hits == [f"start:claim_{order_id}"]


@pytest.mark.asyncio
async def test_claim_order_atomic_update(session):
    order = await _seed_order(session)
    first, _ = await claim_order(session, order.id, 1)
    second, current = await claim_order(session, order.id, 2)
    assert first == "ok"
    assert second == "taken"
    assert current is not None
    assert current.driver_id == 1


@pytest.mark.asyncio
async def test_banned_driver_cannot_claim(session):
    order = await _seed_order(session)
    session.add(
        Driver(
            telegram_id=9401,
            full_name="Blok",
            car_model="Cobalt",
            car_number="40 A 123 BA",
            phone="+998901112233",
            status=DriverStatus.BANNED.value,
        )
    )
    await session.commit()
    bot = StubBot()
    user = TgUser(id=9401, is_bot=False, first_name="Blok")
    text = await process_claim(bot, session, order_id=order.id, user=user)
    assert "ruxsat bermaydi" in text
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.status == OrderStatus.PENDING.value
