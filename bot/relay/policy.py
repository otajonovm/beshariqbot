"""Guruh siyosati keshi: relay / o'chirish flaglari DB dan, xotirada.

Issiq yo'lda (har xabar) DB so'ralmaydi. Kesh bot_groups o'zgarganda yangilanadi.
Kesh bo'sh bo'lsa (DB yuklanmagan) — eski config mantiqi (SWEEP_GROUP_IDS) ishlaydi.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class GroupPolicy:
    chat_id: int
    approved: bool = True
    is_main: bool = False
    is_channel: bool = False
    relay: bool = True
    delete: bool = False
    driver_posts: bool = True
    auto_posts: bool = True
    # None = hali bilmaymiz (o'chirib ko'ramiz); False = huquq yo'q
    can_delete: bool | None = None
    can_post: bool | None = None


_policies: dict[int, GroupPolicy] = {}
_cannot_delete: set[int] = set()
_warned_no_delete: set[int] = set()


def put(row: Any) -> GroupPolicy:
    """BotGroup qatoridan siyosatni yangilash."""
    policy = GroupPolicy(
        chat_id=int(row.chat_id),
        approved=bool(row.approved),
        is_main=bool(row.is_main),
        is_channel=(getattr(row, "chat_type", "") or "") == "channel",
        relay=bool(row.flag_relay_source),
        delete=bool(row.flag_delete_original),
        driver_posts=bool(getattr(row, "flag_driver_posts", True)),
        auto_posts=bool(getattr(row, "flag_auto_posts", True)),
        can_delete=row.can_delete,
        can_post=getattr(row, "can_post", None),
    )
    _policies[policy.chat_id] = policy
    if policy.can_delete is False:
        _cannot_delete.add(policy.chat_id)
    elif policy.can_delete is True:
        _cannot_delete.discard(policy.chat_id)
        _warned_no_delete.discard(policy.chat_id)
    return policy


def load(rows: list[Any]) -> None:
    _policies.clear()
    _cannot_delete.clear()
    for row in rows:
        put(row)


def get(chat_id: int) -> GroupPolicy | None:
    return _policies.get(chat_id)


def clear() -> None:
    _policies.clear()
    _cannot_delete.clear()
    _warned_no_delete.clear()


def mark_cannot_delete(chat_id: int) -> None:
    """Bot o'chira olmasa — guruh o'chirishdan chiqariladi (legacy guruhlarda ham)."""
    _cannot_delete.add(chat_id)
    policy = _policies.get(chat_id)
    if policy is not None:
        policy.can_delete = False


def mark_no_delete_warned(chat_id: int) -> bool:
    """Bir guruh uchun adminga faqat bir marta ogohlantirish yuborish."""
    if chat_id in _warned_no_delete:
        return False
    _warned_no_delete.add(chat_id)
    return True


def sweep_enabled(chat_id: int, legacy_sweep_ids: set[int]) -> bool:
    """O'chirib + asosiy guruhga o'tkazish yoqilganmi (huquq tekshirilmasdan)."""
    policy = _policies.get(chat_id)
    if policy is None:
        return chat_id in legacy_sweep_ids
    return (
        policy.approved
        and policy.delete
        and not policy.is_main
        and not policy.is_channel
    )


def sweep_chat_ids(legacy_sweep_ids: set[int]) -> set[int]:
    ids = {cid for cid in _policies if sweep_enabled(cid, legacy_sweep_ids)}
    if not _policies:
        ids |= set(legacy_sweep_ids)
    return ids


def can_delete_here(chat_id: int) -> bool:
    if chat_id in _cannot_delete:
        return False
    policy = _policies.get(chat_id)
    return policy is None or policy.can_delete is not False


def relay_enabled(chat_id: int) -> bool | None:
    """None — kesh yo'q (config mantiqi). Aks holda guruh flagi."""
    policy = _policies.get(chat_id)
    if policy is None:
        return None
    return policy.approved and policy.relay and not policy.is_main and not policy.is_channel


def driver_post_ids(*, auto: bool = False) -> list[int] | None:
    """Haydovchi / avto e'lon targetlari (DB keshi).

    None — kesh bo'sh, chaqiruvchi env fallback ishlatadi.
    Bo'sh ro'yxat — kesh bor, lekin hech qaysi guruhda flag yo'q.
    """
    if not _policies:
        return None
    out: list[int] = []
    for policy in _policies.values():
        if not policy.approved or policy.is_main:
            continue
        if policy.can_post is False:
            continue
        if auto and not policy.auto_posts:
            continue
        if not auto and not policy.driver_posts:
            continue
        out.append(policy.chat_id)
    return out
