"""Buyurtma preview, atomik olish va voronka statistikasi."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.database.db_requests import (
    create_order,
    get_order_driver_event_stats,
    record_order_driver_event,
    take_order,
    upsert_user,
)
from bot.database.models import (
    ORDER_EVENT_ATTEMPT,
    ORDER_EVENT_SUCCESS,
    ORDER_EVENT_VIEW,
    Base,
    OrderStatus,
    OrderType,
    User,
)
from bot.keyboards.inline_kb import deal_kb, preview_kb


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as sess:
        yield sess
    await engine.dispose()


async def _pending_order(session: AsyncSession):
    await upsert_user(session, 11, "Mijoz Ali", "mijoz", phone="+998901110011")
    order = await create_order(
        session,
        order_type=OrderType.TAXI.value,
        passenger_id=11,
        direction="beshariq_tashkent",
        phone="+998901110011",
        seats="2 kishi",
    )
    await session.commit()
    return order


def test_preview_text_has_required_fields():
    from bot.database.models import Order

    order = Order(
        id=42,
        order_type=OrderType.TAXI.value,
        status=OrderStatus.PENDING.value,
        passenger_id=11,
        direction="beshariq_tashkent",
        phone="+998901110011",
        seats="2 kishi",
    )
    passenger = User(telegram_id=11, full_name="Mijoz Ali", username="mijoz")
    text = order.to_driver_preview_text(passenger)
    assert "Buyurtma #42" in text
    assert "Beshariq" in text
    assert "Yo'lovchi" in text
    assert "2 kishi" in text
    assert "+998901110011" in text
    assert "Mijoz Ali" in text
    assert "Kutilmoqda" in text
    assert "Ha, oldim" in text


def test_preview_and_taken_buttons():
    preview = preview_kb(7, phone="+998901110011", passenger_id=11, passenger_username="mijoz")
    labels = [btn.text for row in preview.inline_keyboard for btn in row]
    data = [btn.callback_data for row in preview.inline_keyboard for btn in row]
    assert labels[0] == "🟢 Ha, oldim"
    assert "claimok:7" in data
    assert "claimno:7" in data
    assert "📞 Qo'ng'iroq" in labels
    assert "✍️ Yozish" in labels

    taken = deal_kb(7, phone="+998901110011", passenger_id=11, taken=True)
    taken_labels = [btn.text for row in taken.inline_keyboard for btn in row]
    taken_data = [btn.callback_data for row in taken.inline_keyboard for btn in row]
    assert "🟢 Ha, oldim" not in taken_labels
    assert "deal_ok:7" not in taken_data
    assert "❌ Yo'q, kelisha olmadik" in taken_labels


async def test_take_order_is_atomic(session: AsyncSession):
    order = await _pending_order(session)
    first, taken = await take_order(session, order.id, 101)
    second, other = await take_order(session, order.id, 202)
    assert first == "ok"
    assert taken is not None
    assert taken.status == OrderStatus.CONFIRMED.value
    assert taken.driver_id == 101
    assert second == "taken"
    assert other is not None
    assert other.driver_id == 101

    again, same = await take_order(session, order.id, 101)
    assert again == "already"
    assert same is not None
    assert same.driver_id == 101


async def test_event_stats_dedup_update_and_success(session: AsyncSession):
    order = await _pending_order(session)
    assert await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_VIEW,
        telegram_update_id=500,
    )
    assert not await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_VIEW,
        telegram_update_id=500,
    )
    assert not await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_VIEW,
        telegram_update_id=501,
    )
    assert await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_ATTEMPT,
        telegram_update_id=600,
    )
    assert not await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_ATTEMPT,
        telegram_update_id=600,
    )
    assert await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_ATTEMPT,
        telegram_update_id=601,
    )
    assert await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_SUCCESS,
        telegram_update_id=601,
    )
    assert not await record_order_driver_event(
        session,
        order_id=order.id,
        user_id=101,
        action=ORDER_EVENT_SUCCESS,
        telegram_update_id=602,
    )
    await session.commit()
    stats = await get_order_driver_event_stats(session, days=1)
    assert stats == {"views": 1, "attempts": 2, "successes": 1}


from datetime import UTC, datetime
from types import SimpleNamespace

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

from bot.database.models import Order
from bot.handlers.group import complete_take, show_order_preview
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


class StubBot:
    def __init__(self, *, privacy_fail: bool = False) -> None:
        self.sent: list[dict] = []
        self.privacy_fail = privacy_fail
        self._mid = 10

    def _maybe_privacy(self, reply_markup) -> None:
        if not self.privacy_fail or reply_markup is None:
            return
        urls = [
            btn.url or ""
            for row in reply_markup.inline_keyboard
            for btn in row
        ]
        if any(url.startswith("tg://user?id=") for url in urls):
            raise TelegramBadRequest(
                method=SendMessage(chat_id=1, text="x"),
                message="Bad Request: BUTTON_USER_PRIVACY_RESTRICTED",
            )

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self._maybe_privacy(reply_markup)
        self._mid += 1
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return SimpleNamespace(message_id=self._mid, reply_markup=reply_markup)

    async def send_photo(self, chat_id, photo, caption=None, reply_markup=None, **kwargs):
        self._maybe_privacy(reply_markup)
        self._mid += 1
        self.sent.append({"chat_id": chat_id, "text": caption, "reply_markup": reply_markup})
        return SimpleNamespace(message_id=self._mid, reply_markup=reply_markup)

    async def edit_message_text(self, **kwargs):
        return None

    async def edit_message_caption(self, **kwargs):
        return None


class FakeState:
    async def clear(self) -> None:
        return None

    async def update_data(self, **kwargs) -> None:
        return None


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


def test_claim_payload_parser():
    assert parse_claim_payload("claim_42") == 42
    assert parse_claim_payload("claim_") is None
    assert parse_claim_payload("claim_abc") is None
    assert parse_claim_payload("order") is None
    assert parse_claim_payload("claim_0") is None
    assert claim_kb(42).inline_keyboard[0][0].url.endswith("start=claim_42")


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
    assert bot.sent == []


@pytest.mark.asyncio
async def test_valid_payload_finds_order(session):
    order = await _pending_order(session)
    bot = StubBot()
    user = TgUser(id=9001, is_bot=False, first_name="Haydovchi")
    text = await show_order_preview(bot, session, order_id=order.id, user=user)
    assert text == ""
    assert any("Buyurtma #" in (item.get("text") or "") for item in bot.sent)
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.status == OrderStatus.PENDING.value
    assert fresh.driver_id is None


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
async def test_same_payload_ten_times_does_not_assign(session):
    order = await _pending_order(session)
    bot = StubBot()
    user = TgUser(id=9002, is_bot=False, first_name="Haydovchi")
    for index in range(10):
        text = await show_order_preview(
            bot,
            session,
            order_id=order.id,
            user=user,
            telegram_update_id=7000 + index,
        )
        assert text == ""
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.status == OrderStatus.PENDING.value
    assert fresh.driver_id is None
    previews = [item for item in bot.sent if "Buyurtma #" in (item.get("text") or "")]
    assert len(previews) == 10


@pytest.mark.asyncio
async def test_two_drivers_race_only_one_wins(session_maker):
    async with session_maker() as session:
        order = await _pending_order(session)
        order_id = order.id

    async def _take(driver_id: int) -> str:
        async with session_maker() as sess:
            bot = StubBot()
            user = TgUser(id=driver_id, is_bot=False, first_name=f"D{driver_id}")
            text, _order = await complete_take(bot, sess, order_id=order_id, user=user)
            return text

    import asyncio

    first, second = await asyncio.gather(_take(9101), _take(9102))
    winners = [text for text in (first, second) if text.startswith("✅")]
    losers = [text for text in (first, second) if "boshqa haydovchi" in text]
    assert len(winners) == 1
    assert len(losers) == 1
    async with session_maker() as session:
        fresh = await session.get(Order, order_id)
        assert fresh is not None
        assert fresh.driver_id in {9101, 9102}
        assert fresh.status == OrderStatus.CONFIRMED.value


@pytest.mark.asyncio
async def test_expired_order_rejected(session):
    order = await _pending_order(session)
    order.status = OrderStatus.CANCELLED.value
    await session.commit()
    bot = StubBot()
    user = TgUser(id=9003, is_bot=False, first_name="Haydovchi")
    text = await show_order_preview(bot, session, order_id=order.id, user=user)
    assert "bekor qilingan" in text
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.driver_id is None
    assert bot.sent == []


@pytest.mark.asyncio
async def test_already_taken_order_not_reassigned(session):
    order = await _pending_order(session)
    bot = StubBot()
    first = TgUser(id=9004, is_bot=False, first_name="Birinchi")
    second = TgUser(id=9005, is_bot=False, first_name="Ikkinchi")
    ok, _ = await complete_take(bot, session, order_id=order.id, user=first)
    taken = await show_order_preview(bot, session, order_id=order.id, user=second)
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
    async with session_maker() as session:
        await upsert_user(session, 21, "A", "a_user", phone="+998901110021")
        await upsert_user(session, 22, "B", "b_user", phone="+998901110022")
        from bot.database.db_requests import create_order

        order_a = await create_order(
            session,
            order_type=OrderType.TAXI.value,
            passenger_id=21,
            direction="beshariq_tashkent",
            phone="+998901110021",
        )
        order_b = await create_order(
            session,
            order_type=OrderType.TAXI.value,
            passenger_id=22,
            direction="beshariq_tashkent",
            phone="+998901110022",
        )
        await session.commit()
        id_a, id_b = order_a.id, order_b.id

    async def _preview(order_id: int, driver_id: int) -> str:
        async with session_maker() as sess:
            bot = StubBot()
            user = TgUser(id=driver_id, is_bot=False, first_name=f"D{driver_id}")
            return await show_order_preview(bot, sess, order_id=order_id, user=user)

    import asyncio

    left, right = await asyncio.gather(_preview(id_a, 9201), _preview(id_b, 9202))
    assert left == ""
    assert right == ""


@pytest.mark.asyncio
async def test_privacy_button_fallback_still_delivers_details(session):
    await upsert_user(session, 31, "Maxfiy Mijoz", None, phone="+998901110031")
    from bot.database.db_requests import create_order

    order = await create_order(
        session,
        order_type=OrderType.TAXI.value,
        passenger_id=31,
        direction="beshariq_tashkent",
        phone="+998901110031",
    )
    await session.commit()
    bot = StubBot(privacy_fail=True)
    user = TgUser(id=9006, is_bot=False, first_name="Haydovchi")
    text = await show_order_preview(bot, session, order_id=order.id, user=user)
    assert text == ""
    assert any("Buyurtma #" in (item.get("text") or "") for item in bot.sent)
    fresh = await session.get(Order, order.id)
    assert fresh is not None
    assert fresh.status == OrderStatus.PENDING.value


@pytest.mark.asyncio
async def test_html_in_passenger_name_does_not_break_delivery(session):
    await upsert_user(session, 41, "Ali <script>", "safe_user", phone="+998901110041")
    from bot.database.db_requests import create_order

    order = await create_order(
        session,
        order_type=OrderType.TAXI.value,
        passenger_id=41,
        direction="beshariq_tashkent",
        phone="+998901110041",
    )
    await session.commit()
    bot = StubBot()
    user = TgUser(id=9007, is_bot=False, first_name="Haydovchi")
    text = await show_order_preview(bot, session, order_id=order.id, user=user)
    assert text == ""
    body = next(item["text"] for item in bot.sent if "Buyurtma #" in item.get("text", ""))
    assert "<script>" not in body
    assert "Ali &lt;script&gt;" in body


class _Flow(StatesGroup):
    confirm = State()


@pytest.mark.asyncio
async def test_start_claim_wins_over_driver_fsm():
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
        text="/start claim_15",
    )
    await dp.feed_update(bot, Update(update_id=77, message=msg))
    await bot.session.close()
    assert hits == ["start:claim_15"]
