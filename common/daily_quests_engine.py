# -*- coding: utf-8 -*-
"""
Daily Work Quests Engine (Ежедневные наряды ТГАЧА).
Генерирует 3 ежедневных наряда на смену, отслеживает прогресс и выдает Премию от Абу (+7,500 ₪ + Мусорный Лутбокс).
"""

import time
from datetime import datetime, timezone
from typing import Dict, Any, Tuple, Optional


QUEST_POOL = [
    {"id": "work_shifts", "title": "💼 Отработать 2 смены на любой карьере", "target": 2},
    {"id": "side_hustle", "title": "🍾 Выполнить 1 любую шабашку (бутылки/помойка/стикеры)", "target": 1},
    {"id": "risk_action", "title": "🚪 Расклеить стикеры или порыться в помойке", "target": 1},
]

DAILY_REWARD_CASH = 7500
DAILY_REWARD_ITEM = "trash_lootbox"


def _get_current_date_str(ts: Optional[int] = None) -> str:
    # Use MSK date (UTC+3)
    t = ts if ts is not None else int(time.time())
    dt = datetime.fromtimestamp(t + 3 * 3600, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def get_or_create_daily_quests(user_items: dict, now: Optional[int] = None) -> Dict[str, Any]:
    """
    Returns current daily quests dict. If day rolled over or payload is corrupt/empty,
    generates fresh daily quests from QUEST_POOL.
    """
    date_str = _get_current_date_str(now)
    dq = user_items.get("daily_quests")
    has_valid_quests = (
        isinstance(dq, dict)
        and dq.get("date") == date_str
        and isinstance(dq.get("quests"), list)
        and any(isinstance(q, dict) and q.get("id") for q in dq["quests"])
    )
    if not has_valid_quests:
        quests = [
            {
                "id": q["id"],
                "title": q["title"],
                "target": q["target"],
                "progress": 0,
            }
            for q in QUEST_POOL
        ]
        dq = {
            "date": date_str,
            "quests": quests,
            "claimed": False,
            "reward_cash": DAILY_REWARD_CASH,
            "reward_item": DAILY_REWARD_ITEM,
        }
        user_items["daily_quests"] = dq
    return dq


def record_quest_progress(user_items: dict, event_type: str, count: int = 1, now: Optional[int] = None) -> bool:
    """
    Records progress for the given event type.
    Event types:
    - 'work': increments 'work_shifts'
    - 'side_hustle': increments 'side_hustle'
    - 'risk_action': increments 'risk_action' and 'side_hustle'
    """
    safe_count = _safe_quest_int(count, default=0)
    if safe_count <= 0:
        return False

    norm_event = str(event_type or "").strip().lower()
    dq = get_or_create_daily_quests(user_items, now=now)
    if dq.get("claimed"):
        return False

    changed = False
    for q in dq.get("quests", []):
        if not isinstance(q, dict):
            continue
        qid = q.get("id")
        if (norm_event == "work" and qid == "work_shifts") or \
           (norm_event in ("side_hustle", "risk_action") and qid == "side_hustle") or \
           (norm_event == "risk_action" and qid == "risk_action"):
            old_p = _safe_quest_int(q.get("progress", 0))
            target = max(1, _safe_quest_int(q.get("target", 1), 1))
            new_p = min(target, old_p + safe_count)
            if new_p != old_p:
                q["progress"] = new_p
                changed = True
    return changed


def _safe_quest_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return default


def are_all_quests_completed(user_items: dict, now: Optional[int] = None) -> bool:
    dq = get_or_create_daily_quests(user_items, now=now)
    quests = dq.get("quests", [])
    if not isinstance(quests, list) or not quests:
        return False
    return all(
        _safe_quest_int(q.get("progress", 0)) >= max(1, _safe_quest_int(q.get("target", 1), 1))
        for q in quests
        if isinstance(q, dict)
    )


def claim_daily_quests_reward(user_items: dict, now: Optional[int] = None) -> Tuple[bool, int, str, Optional[str]]:
    """
    Claims the daily reward.
    Returns: (is_success, reward_cash, text_message, reward_item)
    """
    dq = get_or_create_daily_quests(user_items, now=now)
    if dq.get("claimed"):
        return False, 0, "❌ Ты уже забрал премию от Абу за сегодня! Приходи завтра.", None

    if not are_all_quests_completed(user_items, now=now):
        return False, 0, "❌ Не все наряды смены выполнены! Закрой все 3 пункта.", None

    dq["claimed"] = True
    raw_cash = _safe_quest_int(dq.get("reward_cash", DAILY_REWARD_CASH), DAILY_REWARD_CASH)
    cash = min(raw_cash, DAILY_REWARD_CASH)
    item = dq.get("reward_item") or DAILY_REWARD_ITEM

    msg = (
        f"🎖 <b>ПРЕМИЯ ОТ АБУ ПОЛУЧЕНА!</b>\n\n"
        f"Ты честно выполнил все 3 наряда дня и принес пользу борде!\n"
        f"💰 Премия: <b>+{cash:,} ₪</b>\n"
        f"📦 Бонус: <b>Мусорный Лутбокс</b> добавлен в инвентарь!\n\n"
        f"<i>«Молодец, работяга. Не всё же тебе в /b/ говно постить.» — Абу</i>"
    )
    return True, cash, msg, item


def format_quests_ready_hint(user_items: dict, now: Optional[int] = None) -> str:
    """Returns a compact toast/banner hint when all 3 daily quests are completed but unclaimed."""
    dq = get_or_create_daily_quests(user_items, now=now)
    if dq.get("claimed") or not are_all_quests_completed(user_items, now=now):
        return ""
    raw_cash = _safe_quest_int(dq.get("reward_cash", DAILY_REWARD_CASH), DAILY_REWARD_CASH)
    reward_cash = min(raw_cash, DAILY_REWARD_CASH)
    return f"🎁 Все наряды дня закрыты! Открой /work → «Наряд дня» и забери +{reward_cash:,} ₪ + лутбокс!"


def render_quests_text(user_items: dict, now: Optional[int] = None) -> Tuple[str, bool]:
    """
    Renders human-readable status for quests modal.
    Returns: (text, can_claim)
    """
    dq = get_or_create_daily_quests(user_items, now=now)
    date_str = dq.get("date", "")
    claimed = dq.get("claimed", False)
    all_done = are_all_quests_completed(user_items, now=now)

    lines = [
        f"📋 <b>ЕЖЕДНЕВНЫЙ НАРЯД НА СМЕНУ [{date_str}]</b>",
        f"<code>{'—'*28}</code>",
        "Выполняй ежедневные задачи Двачера и забирай премию от Абу:\n"
    ]

    reward_cash = _safe_quest_int(dq.get("reward_cash", DAILY_REWARD_CASH), DAILY_REWARD_CASH)

    for idx, q in enumerate(dq.get("quests", []), 1):
        if not isinstance(q, dict):
            continue
        p = _safe_quest_int(q.get("progress", 0))
        t = max(1, _safe_quest_int(q.get("target", 1), 1))
        status_icon = "✅" if p >= t else f"⏳ <b>[{p}/{t}]</b>"
        lines.append(f"{idx}. {q.get('title', 'Наряд')}\n   Статус: {status_icon}")

    lines.append(f"<code>{'—'*28}</code>")
    if claimed:
        lines.append("🎁 <b>Статус:</b> Премия за сегодня уже получена! Жди 00:00 МСК.")
        lines.append("📦 <i>Кейс ждёт в /shop → Лутбоксы.</i>")
        lines.append("🧭 <i>Дальше:</i> <code>/market</code> • <code>/auction</code> • <code>/bet</code> • <code>/court</code> • <code>/battle</code> • <code>/bank</code>")
        can_claim = False
    elif all_done:
        lines.append(f"🎉 <b>Все наряды закрыты!</b> Забери <b>+{reward_cash:,} ₪</b> и лутбокс кнопкой ниже!")
        can_claim = True
    else:
        lines.append(f"💡 <i>Закрой все пункты кнопками ниже, чтобы забрать +{reward_cash:,} ₪ и лутбокс.</i>")
        lines.append("🧭 <i>После смены:</i> <code>/market</code> • <code>/auction</code> • <code>/bet</code> • <code>/court</code> • <code>/battle</code> • <code>/bank</code>")
        can_claim = False

    return "\n".join(lines), can_claim


def build_quests_keyboard(user_items: dict, now: Optional[int] = None) -> Any:
    """
    Builds inline navigation keyboard for daily work quests:
    - Claim button when all 3 quests are done (or Lootboxes button after claiming).
    - 1-tap action buttons for incomplete quests (bottles / dumpster / flyers).
    - Cross-links into live economy & social loops (market, auction, bet, court, bank).
    """
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    dq = get_or_create_daily_quests(user_items, now=now)
    claimed = bool(dq.get("claimed"))
    all_done = are_all_quests_completed(user_items, now=now)
    reward_cash = _safe_quest_int(dq.get("reward_cash", DAILY_REWARD_CASH), DAILY_REWARD_CASH)

    rows = []
    if all_done and not claimed:
        rows.append([
            InlineKeyboardButton(
                text=f"🎁 Забрать премию от Абу (+{reward_cash:,} ₪)",
                callback_data="work_claim_quests",
            )
        ])
    elif claimed:
        rows.append([
            InlineKeyboardButton(text="📦 Открыть кейсы (/shop)", callback_data="shop_cat_lootbox"),
        ])
    else:
        progress_map = {}
        for q in dq.get("quests", []):
            if isinstance(q, dict) and q.get("id"):
                p = _safe_quest_int(q.get("progress", 0))
                t = max(1, _safe_quest_int(q.get("target", 1), 1))
                progress_map[q["id"]] = p >= t

        hustle_row = []
        if not progress_map.get("side_hustle", False):
            hustle_row.append(InlineKeyboardButton(text="🍾 Бутылки", callback_data="work_bottles"))
        if not progress_map.get("risk_action", False) or not progress_map.get("side_hustle", False):
            hustle_row.append(InlineKeyboardButton(text="🗑 Помойка", callback_data="work_dumpster"))
            hustle_row.append(InlineKeyboardButton(text="🚪 Стикеры", callback_data="work_flyers"))
        if hustle_row:
            rows.append(hustle_row)

    rows.append([
        InlineKeyboardButton(text="🛒 Барахолка", callback_data="market_main_hub"),
        InlineKeyboardButton(text="🏛 Аукцион", callback_data="auc_page:1"),
    ])
    rows.append([
        InlineKeyboardButton(text="📈 Ставки", callback_data="bet:hub"),
        InlineKeyboardButton(text="⚖️ Суд", callback_data="court:info"),
    ])
    rows.append([
        InlineKeyboardButton(text="👕 Гардероб", callback_data="wardrobe_dressing_room"),
        InlineKeyboardButton(text="👥 Рефералы", callback_data="prof_ref"),
    ])
    rows.append([
        InlineKeyboardButton(text="🏦 Банк Абу", callback_data="bank_main_hub"),
        InlineKeyboardButton(text="🔙 Назад к бирже", callback_data="work_refresh"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)
