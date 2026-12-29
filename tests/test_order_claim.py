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
