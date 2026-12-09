from __future__ import annotations

from datetime import UTC, datetime

from bot.relay.card import RelayCard, contact_url, format_tashkent_time, message_url, render


def test_private_supergroup_links_and_tashkent_time() -> None:
    utc_dt = datetime(2026, 11, 30, 9, 15, tzinfo=UTC)
    text, markup = render(
        RelayCard(
            user_id=5,
            full_name="<Ali & Vali>",
            username="Ali_User",
            chat_id=-100123,
            chat_title="A&B <Taxi>",
            chat_username=None,
            message_id=9,
            body='taksi <kerak> & "tezkor"',
            phones=["+998901112233"],
            sent_at=utc_dt,
        )
    )
    assert '<a href="https://t.me/Ali_User">&lt;Ali &amp; Vali&gt;</a>' in text
    assert "(@Ali_User)" in text
    assert "📱 <code>+998901112233</code>" in text
    assert "📍 Guruh: A&amp;B &lt;Taxi&gt;" in text
    assert "🕒 30.11.2026 14:15" in text
    assert '💬 taksi &lt;kerak&gt; &amp; "tezkor"' in text
    buttons = [button for row in markup.inline_keyboard for button in row]
    urls = [button.url for button in buttons]
    assert "https://t.me/Ali_User" in urls
    assert "https://t.me/c/123/9" in urls
    contact = next(b for b in buttons if b.url == "https://t.me/Ali_User")
    assert contact.text == "✉️ Lichkaga yozish"
    assert contact.style == "success"


def test_public_group_and_no_username() -> None:
    assert message_url(-100555, 4, "taxi_chat") == "https://t.me/taxi_chat/4"
    assert contact_url(9, None) == "tg://user?id=9"
    assert contact_url(9, "Ali_User") == "https://t.me/Ali_User"
    text, markup = render(
        RelayCard(
            user_id=9,
            full_name="",
            username=None,
            chat_id=-100555,
            chat_title="Ommaviy",
            chat_username="taxi_chat",
            message_id=4,
            body="ketaman",
            phones=[],
            sent_at=datetime(2026, 5, 1, 0, 5, tzinfo=UTC),
        )
    )
    assert '<a href="tg://user?id=9">Yo\'lovchi</a>' in text
    assert "📱" not in text
    assert "🕒 01.05.2026 05:05" in text
    buttons = [button for row in markup.inline_keyboard for button in row]
    urls = [button.url for button in buttons]
    assert "tg://user?id=9" in urls
    assert "https://t.me/taxi_chat/4" in urls
    contact = next(b for b in buttons if b.url == "tg://user?id=9")
    assert contact.text == "✉️ Lichkaga yozish"


def test_hide_origin_omits_origin_button() -> None:
    _, markup = render(
        RelayCard(
            user_id=9,
            full_name="Karim",
            username=None,
            chat_id=-100555,
            chat_title="Ommaviy",
            chat_username="taxi_chat",
            message_id=4,
            body="taksi kerak",
            phones=[],
            hide_origin=True,
        )
    )
    urls = [b.url for row in markup.inline_keyboard for b in row]
    assert urls == ["tg://user?id=9"]


def test_format_tashkent_time_handles_naive_utc() -> None:
    naive = datetime(2026, 1, 10, 19, 30)
    assert format_tashkent_time(naive) == "11.01.2026 00:30"
