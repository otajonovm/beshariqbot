"""Xom e'lon: stil, limit, guruh tartibi."""

from __future__ import annotations

from types import SimpleNamespace

from bot.database.models import Driver, DriverStatus
from bot.relay import policy as relay_policy
from bot.services import driver_raw_post as raw
from bot.services.bot_groups import driver_post_chat_ids


def _driver(**kwargs) -> Driver:
    base = dict(
        telegram_id=5001,
        full_name="Test Haydovchi",
        car_model="Cobalt",
        car_number="40 A 123 BA",
        phone="+998901112233",
        username="test_driver",
        status=DriverStatus.ACTIVE.value,
    )
    base.update(kwargs)
    return Driver(**base)


def _group(**kwargs) -> SimpleNamespace:
    base = dict(
        chat_id=-100999000111,
        approved=True,
        is_main=False,
        chat_type="supergroup",
        can_post=True,
        can_delete=True,
        flag_relay_source=True,
        flag_delete_original=False,
        flag_driver_posts=True,
        flag_auto_posts=True,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_compose_card_style():
    driver = _driver()
    body = raw.compose_body(
        "Beshariqdan 2 joy\nNarxi 200000",
        driver,
        departure_text="Hozir yuryapman",
    )
    assert "HOZIRGA" in body
    assert "2 ta JOY BOR" in body
    assert "BESHARIQ" in body.upper() or "Beshariq" in body
    assert "+998901112233" in body
    assert "Test Haydovchi" in body
    assert "Cobalt" in body


def test_post_limit_disabled_when_zero(monkeypatch):
    monkeypatch.setattr(raw.settings, "driver_post_limit_per_hour", 0)
    raw._post_times.clear()
    uid = 777
    for _ in range(50):
        assert raw.check_post_limit(uid, now=100.0)[0] is True
        raw.record_post(uid, now=100.0)
    assert len(raw._post_times[uid]) == 0


def test_post_limit_blocks_after_quota(monkeypatch):
    monkeypatch.setattr(raw.settings, "driver_post_limit_per_hour", 2)
    raw._post_times.clear()
    uid = 777
    assert raw.check_post_limit(uid, now=100.0)[0] is True
    raw.record_post(uid, now=100.0)
    raw.record_post(uid, now=110.0)
    ok, wait = raw.check_post_limit(uid, now=120.0)
    assert ok is False
    assert wait > 0
    ok2, _ = raw.check_post_limit(uid, now=100.0 + 3600.0)
    assert ok2 is True


def test_save_and_get_last_raw():
    raw._last_raw.clear()
    payload = raw.RawPayload(text="joy bor", photo_file_id="photo123")
    raw.save_last_raw(42, payload)
    last = raw.get_last_raw(42)
    assert last is not None
    assert last.text == "joy bor"
    assert last.photo_file_id == "photo123"


def test_format_result_mentions_failures():
    text = raw.format_result([1, 2], [(-100, "Forbidden: bot was kicked")])
    assert "Yuborildi: <b>2</b>" in text
    assert "Xato: <b>1</b>" in text
    assert "-100" in text


def test_driver_posts_skip_426_global_include_others():
    relay_policy.clear()
    raw._unreachable_chats.clear()
    targets = raw.post_targets()
    primary = -1003956911813
    assert primary not in targets
    assert -1004421198641 in targets
    assert -1001418149211 in targets
    for cid in raw.settings.group_ids:
        if cid == primary:
            assert cid not in targets
        else:
            assert cid in targets


def test_new_admin_group_included_in_post_targets():
    """Yangi guruh DB da flag_driver_posts=ON bo'lsa — env da bo'lmasa ham e'lon ketadi."""
    relay_policy.clear()
    raw._unreachable_chats.clear()
    new_id = -100777888999
    assert new_id not in raw.settings.resolved_driver_post_group_ids

    relay_policy.put(
        _group(chat_id=new_id, flag_driver_posts=True, flag_auto_posts=True)
    )
    # Env dagi boshqa guruhlar ham keshda bo'lsin (faqat yangisi emas)
    for cid in raw.settings.resolved_driver_post_group_ids[:2]:
        relay_policy.put(_group(chat_id=cid))

    targets = raw.post_targets()
    assert new_id in targets
    assert -1003956911813 not in targets


def test_driver_post_chat_ids_respects_flag_off():
    groups = [
        _group(chat_id=-1001, flag_driver_posts=True),
        _group(chat_id=-1002, flag_driver_posts=False),
        _group(chat_id=-1003, is_main=True, flag_driver_posts=True),
    ]
    assert driver_post_chat_ids(groups) == [-1001]
    assert driver_post_chat_ids(groups, auto=True) == [-1001, -1002]


def test_clear_unreachable_restores_target():
    relay_policy.clear()
    raw._unreachable_chats.clear()
    cid = -1004421198641
    raw._unreachable_chats.add(cid)
    assert cid not in raw.post_targets()
    raw.clear_unreachable_chat(cid)
    assert cid in raw.post_targets()


def test_normalize_short_group_id():
    from bot.config import Settings

    assert Settings._normalize_chat_id("4421198641") == -1004421198641
    assert Settings._normalize_chat_id("-1004421198641") == -1004421198641
