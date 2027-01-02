"""
ВНИМАНИЕ: пять обработчиков этого модуля НЕДОСТИЖИМЫ.

/rob, /curse, /mega, /partyvan и /shit объявлены ещё и в main.py прямо на
dp. Обработчики самого Dispatcher разрешаются РАНЬШЕ включённых
под-роутеров, причём независимо от порядка include_router (проверено
прогоном feed_update в обе стороны). Значит работают версии из main.py, а
эти пять не вызываются никогда.

Читающему: правка здесь НЕ ПОПАДЁТ В ПРОД. Я на этом уже обжёгся -
закрывал в cmd_rob гонку с уходом баланса жертвы в минус (коммиты 0071cbc
и 2f075c1), тесты зеленели, а в работающем коде гонка оставалась
открытой ещё двое суток. Живую версию пришлось править отдельно (f70efec).

Хуже того, тесты усиливают иллюзию: tests/test_economy_rob.py,
tests/test_economy_extension.py и tests/test_economy_curse.py импортируют
cmd_rob и cmd_curse ИМЕННО ОТСЮДА. Они проходят, ничего не проверяя в
реальном пути исполнения.

Разбор пяти пар показал, что версии из main.py не просто «текущие», а
более правильные:
  /curse    здесь проклятие пишется в КОЛОНКУ cursed_until, а эффект
            читается из JSON active_items (main.py:3743, 19880) - то есть
            даже будь этот код живым, проклятие не действовало бы
  /shit     при отскоке в базу пишется перечитанный target_items, а
            active_items со снятым shit_gun отбрасывается: предмет НЕ
            расходуется, кидать можно бесконечно
  /mega     pin_chat_message закрепляет в ЛИЧНОМ чате вызвавшего, то есть
            для одного человека; живая версия ставит active_pin на всю
            доску
  /partyvan нет проверки «цель уже в КПЗ надолго» и объявления на доску
  /rob      после переноса защиты равносильны

Что здесь есть ценного и чего нет в живых версиях: message.delete() -
убрать саму команду из чата, что для анонимной доски уместно; проверка
шапочки из фольги в /curse и /partyvan (в живых она есть только у /rob и
/shit); шанс отскока 20% в /shit. Это предложения, а не сделанное.

Живыми в этом модуле остаются только cmd_work_menu (/work, /earn, /bomj,
/job, /economy) и cb_work_action - они в main.py не дублируются.

Состояние отслеживается проверкой handlers в tools/selfcheck.py.
"""

import html
import json
import time
import random
import re
from typing import Any, Tuple
import os
import logging

logger = logging.getLogger(__name__)

from datetime import datetime, timedelta, UTC
from aiogram import Router, types, F, Bot
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from common.anon_identity import get_anon_id
from common.database import record_user_transaction, add_user_global_balance, get_user_global_balance, deduct_user_global_balance

from common.db_pool import get_pool, db_lock, db_transaction

economy_router = Router()

async def _purge_blocked_user(user_id: int, board_id: str | None = None):
    if not board_id:
        return
    try:
        import __main__ as main
        if hasattr(main, 'purge_users_from_board_ram'):
            await main.purge_users_from_board_ram(board_id, [user_id])
    except Exception:
        pass


def apply_tinfoil_damage(
    target_items: dict,
    now: int,
    hours_damage: float = 6.0,
    burn_chance: float = 0.0
) -> tuple[bool, int, int, int]:
    """
    Применяет урон по прочности Шапочки из фольги (tinfoil_hat / tinfoil_until).
    - target_items: dict активных предметов цели (мутируется на месте).
    - now: текущее unix-время (int).
    - hours_damage: сколько часов прочности срезается за удар (гарантированно >= 0).
    - burn_chance: вероятность (0.0..1.0) мгновенного сгорания/разрушения шапочки.
    
    Возвращает кортеж: (destroyed: bool, left_hours: int, left_mins: int, remaining_seconds: int)
    """
    if not isinstance(target_items, dict):
        return True, 0, 0, 0

    # Permanent Mythic Golden Foil Hat immunity
    if (
        target_items.get("equipped_head") == "hat_golden_foil"
        or target_items.get("hat_golden_foil_is_permanent")
        or target_items.get("owned_hat_golden_foil")
    ):
        return False, 999, 59, 86400 * 365

    hat_until = max(
        int(target_items.get("tinfoil_hat", 0) or 0),
        int(target_items.get("tinfoil_until", 0) or 0)
    )

    if hat_until <= now:
        target_items.pop("tinfoil_hat", None)
        target_items.pop("tinfoil_until", None)
        if target_items.get("equipped_head") == "hat_tinfoil":
            target_items.pop("equipped_head", None)
            target_items["hat_tinfoil_expires"] = 0
        return True, 0, 0, 0

    current_remaining = hat_until - now
    damage_sec = max(0, int(max(0.0, float(hours_damage)) * 3600))

    is_burned = False
    if burn_chance > 0.0 and random.random() < min(1.0, max(0.0, float(burn_chance))):
        is_burned = True

    new_remaining = current_remaining - damage_sec
    if is_burned or new_remaining <= 0:
        target_items.pop("tinfoil_hat", None)
        target_items.pop("tinfoil_until", None)
        if target_items.get("equipped_head") == "hat_tinfoil":
            target_items.pop("equipped_head", None)
            target_items["hat_tinfoil_expires"] = 0
        return True, 0, 0, 0
    else:
        new_until = now + new_remaining
        target_items["tinfoil_hat"] = new_until
        target_items["tinfoil_until"] = new_until
        if target_items.get("equipped_head") == "hat_tinfoil":
            target_items["hat_tinfoil_expires"] = new_until
        left_h = new_remaining // 3600
        left_m = (new_remaining % 3600) // 60
        return False, left_h, left_m, new_remaining


def rescue_stranded_inventory_lootboxes(active_items: dict) -> int:
    """
    Moves stranded lootboxes from legacy active_items['inventory'] subdict into canonical
    top-level keys (e.g. 'trash_lootbox' -> 'lootbox_trash', 'gold_safe' -> 'lootbox_gold').
    Returns total count rescued.
    """
    if not isinstance(active_items, dict):
        return 0
    inv = active_items.get("inventory")
    if not isinstance(inv, dict) or not inv:
        return 0
    key_map = {
        "trash_lootbox": "lootbox_trash",
        "lootbox_trash": "lootbox_trash",
        "gold_safe": "lootbox_gold",
        "lootbox_gold": "lootbox_gold",
        "whale_safe": "lootbox_whale",
        "lootbox_whale": "lootbox_whale",
    }
    rescued = 0
    for src_key, dst_key in key_map.items():
        if src_key not in inv:
            continue
        raw_qty = inv.pop(src_key, 0)
        if isinstance(raw_qty, bool):
            qty = 1 if raw_qty else 0
        else:
            try:
                qty = max(0, int(raw_qty))
            except (TypeError, ValueError):
                qty = 0
        if qty > 0:
            cur_val = active_items.get(dst_key, 0)
            try:
                cur_int = 0 if isinstance(cur_val, bool) else max(0, int(cur_val or 0))
            except (TypeError, ValueError):
                cur_int = 0
            active_items[dst_key] = cur_int + qty
            rescued += qty
    if not inv:
        active_items.pop("inventory", None)
    return rescued


def _merge_daily_quests_dicts(primary: Any, other: Any) -> dict | None:
    """
    Merges two daily_quests dicts preferring the newer date, OR on same date:
    claimed=True precedence and MAX per-quest progress (prevents multi-board claim dupes).
    """
    p_ok = isinstance(primary, dict) and bool(primary.get("date"))
    o_ok = isinstance(other, dict) and bool(other.get("date"))
    if not p_ok and not o_ok:
        return None
    if p_ok and not o_ok:
        return dict(primary)
    if o_ok and not p_ok:
        return dict(other)
    p_date = str(primary.get("date", ""))
    o_date = str(other.get("date", ""))
    if p_date > o_date:
        return dict(primary)
    if o_date > p_date:
        return dict(other)
    merged = dict(primary)
    merged["claimed"] = bool(primary.get("claimed") or other.get("claimed"))
    p_quests = primary.get("quests") if isinstance(primary.get("quests"), list) else []
    o_quests = other.get("quests") if isinstance(other.get("quests"), list) else []
    o_prog = {
        q.get("id"): int(q.get("progress", 0) or 0)
        for q in o_quests
        if isinstance(q, dict) and q.get("id")
    }
    merged_quests = []
    for q in p_quests:
        if not isinstance(q, dict):
            continue
        q_copy = dict(q)
        qid = q_copy.get("id")
        if qid in o_prog:
            target = int(q_copy.get("target", 1) or 1)
            q_copy["progress"] = min(target, max(int(q_copy.get("progress", 0) or 0), o_prog[qid]))
        merged_quests.append(q_copy)
    if merged_quests:
        merged["quests"] = merged_quests
    return merged


async def _load_merged_daily_quests_active_items(db: Any, user_id: int, board_id: str, active_items: dict) -> dict:
    """Folds sibling boards' daily_quests into active_items with claimed=True / MAX progress precedence."""
    if db is None or not hasattr(db, "execute"):
        return active_items
    try:
        async with db.execute(
            "SELECT board_id, active_items FROM Users WHERE user_id = ? AND board_id != ?",
            (user_id, board_id),
        ) as cur:
            rows = await cur.fetchall()
    except Exception:
        return active_items
    cur_dq = active_items.get("daily_quests")
    for _ob_id, ob_raw in rows:
        try:
            ob_data = json.loads(ob_raw) if isinstance(ob_raw, str) and ob_raw else {}
        except Exception:
            ob_data = {}
        if not isinstance(ob_data, dict):
            continue
        merged = _merge_daily_quests_dicts(cur_dq, ob_data.get("daily_quests"))
        if merged is not None:
            cur_dq = merged
    if cur_dq is not None:
        active_items["daily_quests"] = cur_dq
    return active_items


async def _sync_daily_quests_cross_board(db: Any, user_id: int, source_board_id: str, active_items: dict) -> None:
    """Persists merged daily_quests state across all sibling board rows."""
    from common.bot_helpers import sync_cross_board_combat_state
    if "daily_quests" in active_items:
        await sync_cross_board_combat_state(
            db, user_id, source_board_id, active_items,
            keys=("daily_quests",),
        )


def _grant_canonical_quest_reward_item(active_items: dict, item: str) -> None:
    """Maps daily quest reward item keys to canonical top-level active_items keys."""
    if not item:
        return
    canonical_map = {
        "trash_lootbox": "lootbox_trash",
        "lootbox_trash": "lootbox_trash",
        "gold_safe": "lootbox_gold",
        "lootbox_gold": "lootbox_gold",
        "whale_safe": "lootbox_whale",
        "lootbox_whale": "lootbox_whale",
    }
    dst_key = canonical_map.get(item)
    if dst_key:
        cur_val = active_items.get(dst_key, 0)
        try:
            cur_int = 0 if isinstance(cur_val, bool) else max(0, int(cur_val or 0))
        except (TypeError, ValueError):
            cur_int = 0
        active_items[dst_key] = cur_int + 1
    else:
        inv = active_items.setdefault("inventory", {})
        inv[item] = inv.get(item, 0) + 1


# ====================
# EARN MENU (Clean Route to Career Hub)
# ====================

async def cmd_work_menu(message: types.Message, board_id: str | None = None):
    """
    Career work hub delegate.
    Primary command routing is handled by main.py:cmd_work (@dp.message(Command(...))).
    """
    if not board_id:
        board_id = "b"
    try:
        from main import cmd_work
        await cmd_work(message, board_id=board_id)
    except Exception:
        pass


def check_flash_ultra_limit(active_items: dict, now: float = None, user_id: int | None = None) -> Tuple[bool, str]:
    """
    Checks Flash Ultra daily usage limit (max 2 per day, min 30 min cooldown between cans).
    Returns (can_use: bool, error_msg: str)
    Cross-board and shared-state synchronized.
    """
    from datetime import datetime, timezone
    if now is None:
        now = time.time()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_int = int(today_str.replace("-", ""))

    # Sync with shared_state if user_id is provided
    shared_uses = 0
    shared_last_ot = 0
    if user_id:
        try:
            from shared_state import get_user_work_cooldowns
            scd = get_user_work_cooldowns(user_id)
            if scd.get("overtime_day") == today_int:
                shared_uses = scd.get("overtime_uses_today", 0)
            shared_last_ot = scd.get("last_overtime", 0)
        except Exception:
            pass

    stored_day = active_items.get("overtime_day")
    if stored_day != today_str:
        active_items["overtime_day"] = today_str
        active_items["overtime_uses_today"] = shared_uses
    else:
        active_items["overtime_uses_today"] = max(active_items.get("overtime_uses_today", 0), shared_uses)

    uses_today = active_items.get("overtime_uses_today", 0)
    if uses_today >= 2:
        return False, "❌ <b>Сердце не выдержит, долбоёб!</b> Лимит Flash Ultra исчерпан (максимум 2 банки в сутки, использовано 2/2). Приходи завтра!"

    last_ot = max(active_items.get("last_overtime", 0), shared_last_ot)
    min_cd = 1800  # 30 минут между банками
    if 0 <= (now - last_ot) < min_cd and last_ot > 0:
        left = min_cd - (now - last_ot)
        mins = max(1, int(left // 60))
        return False, f"⏳ Пульс зашкаливает после прошлой банки! Вторую банку Flash Ultra можно въебать через {mins} мин."

    return True, ""


def record_flash_ultra_use(active_items: dict, now: float = None, user_id: int | None = None) -> int:
    """Records one Flash Ultra usage today. Returns remaining uses today."""
    from datetime import datetime, timezone
    if now is None:
        now = time.time()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_int = int(today_str.replace("-", ""))
    uses_today = active_items.get("overtime_uses_today", 0)
    new_uses = uses_today + 1
    active_items["overtime_day"] = today_str
    active_items["last_overtime"] = int(now)
    active_items["overtime_uses_today"] = new_uses

    if user_id:
        try:
            from shared_state import set_user_work_cooldown
            set_user_work_cooldown(user_id, "overtime_day", today_int)
            set_user_work_cooldown(user_id, "overtime_uses_today", new_uses)
            set_user_work_cooldown(user_id, "last_overtime", int(now))
        except Exception:
            pass

    return max(0, 2 - new_uses)


@economy_router.callback_query(F.data.in_({
    "work_bottles", "work_dumpster", "work_flyers", "work_overtime", "work_sell_mother", "work_microloan"
}))
async def cb_work_action(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    from common.bot_helpers import check_menu_owner, check_user_is_muted, safe_callback_answer
    from common.database import is_shadow_muted as _is_sm_work

    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return

    board_id = board_id or "b"
    user_id = callback.from_user.id
    action = callback.data.replace("work_", "")

    ans_text = ""
    db = await get_pool()
    if await _is_sm_work(user_id, board_id, db=db):
        await safe_callback_answer(callback)
        return
    if await check_user_is_muted(db, user_id, board_id):
        await safe_callback_answer(callback, "🔇 Ты в муте — жди, пока выпустят.", show_alert=True)
        return
    try:
        from common.database import get_isolated_user_ids
        if user_id in await get_isolated_user_ids([user_id], db=db):
            await safe_callback_answer(callback, "🧘 В самоизоляции смены закрыты — выйди через /isolation.", show_alert=True)
            return
    except Exception:
        try:
            async with db.execute(
                "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
                (user_id,),
            ) as iso_c:
                iso_row = await iso_c.fetchone()
                if iso_row and iso_row[0]:
                    await safe_callback_answer(callback, "🧘 В самоизоляции смены закрыты — выйди через /isolation.", show_alert=True)
                    return
        except Exception:
            pass

    now = int(time.time())

    from common.work_engine import is_night_shift_active, WORK_VACANCIES
    from common.daily_quests_engine import record_quest_progress
    from shared_state import get_user_work_cooldowns, set_user_work_cooldown
    night_mult = 1.5 if is_night_shift_active(now) else 1.0

    async with db_transaction(db):
        from common.bot_helpers import _get_user_active_items
        active_items = await _get_user_active_items(db, user_id, board_id)
        if action in ("bottles", "dumpster", "flyers"):
            active_items = await _load_merged_daily_quests_active_items(db, user_id, board_id, active_items)
        shared_cooldowns = get_user_work_cooldowns(user_id)

        # Gear buffs calculation (unified with common.work_engine SSOT, ignores broken/expired items)
        from common.work_engine import _resolve_work_gear_state
        gear = _resolve_work_gear_state(active_items, "", now)
        cd_mult = gear["cooldown_mult"]
        should_persist = False

        if action == "bottles":
            last_bottles = max(active_items.get("last_bottles", 0), shared_cooldowns.get("last_bottles", 0))
            base_cd = int(10800 * cd_mult)  # 3 hours base
            passed = max(0, now - last_bottles) if last_bottles > 0 else base_cd
            if passed < base_cd and last_bottles > 0:
                left = base_cd - passed
                hours = left // 3600
                mins = (left % 3600) // 60
                ans_text = f"⏳ Пункты приема закрыты на переучет! Доступно через {hours}ч {mins}м."
            else:
                base_earned = random.randint(150, 500)
                earned = int(base_earned * night_mult)
                active_items["last_bottles"] = now
                set_user_work_cooldown(user_id, "last_bottles", now)
                record_quest_progress(active_items, "side_hustle", now=now)

                await add_user_global_balance(db, user_id, board_id, earned)
                await record_user_transaction(db, user_id, earned, 'work', 'Сдал стеклотару у теплотрассы')
                should_persist = True
                night_note = " <i>(Ночной тариф x1.5!)</i>" if night_mult > 1.0 else ""
                ans_text = f"🍾 Ты сдал 2 мешка стеклотары у теплотрассы и залутал +{earned} ₪!{night_note}"

        elif action == "dumpster":
            last_dumpster = max(active_items.get("last_dumpster", 0), shared_cooldowns.get("last_dumpster", 0))
            base_cd = int(7200 * cd_mult)  # 2 hours base
            passed = max(0, now - last_dumpster) if last_dumpster > 0 else base_cd
            if passed < base_cd and last_dumpster > 0:
                left = base_cd - passed
                mins = max(1, left // 60)
                ans_text = f"⏳ Баки уже обчистили местные бомжи! Новые отходы через {mins} мин."
            else:
                base_earned = random.randint(100, 800)
                earned = int(base_earned * night_mult)
                active_items["last_dumpster"] = now
                set_user_work_cooldown(user_id, "last_dumpster", now)
                record_quest_progress(active_items, "risk_action", now=now)

                drop_note = ""
                # 5% chance of item drop
                if random.random() < 0.05:
                    drop_choice = random.choice(["trash_lootbox", "beer_cap", "feet_socks"])
                    if drop_choice == "trash_lootbox":
                        active_items["lootbox_trash"] = active_items.get("lootbox_trash", 0) + 1
                    elif drop_choice == "feet_socks":
                        active_items["owned_feet_socks"] = True
                        active_items["feet_socks_expires"] = now + 7 * 86400
                    else:
                        active_items[drop_choice] = active_items.get(drop_choice, 0) + 1
                    drop_names = {
                        "trash_lootbox": "📦 Мусорный Лутбокс",
                        "beer_cap": "🍺 Коллекционная пивная крышка",
                        "feet_socks": "🧦 Дырявые носки бомжа"
                    }
                    drop_note = f"\n✨ <b>НАХОДКА В МУСОРКЕ:</b> {drop_names.get(drop_choice, drop_choice)}!"

                await add_user_global_balance(db, user_id, board_id, earned)
                await record_user_transaction(db, user_id, earned, 'work', 'Порылся в помойке у элитного ЖК')
                should_persist = True
                night_note = " <i>(Ночной тариф x1.5!)</i>" if night_mult > 1.0 else ""
                ans_text = f"🗑 Порылся в контейнерах у ЖК «Алые Паруса»: нашел в кармане выброшенной куртки +{earned} ₪!{night_note}{drop_note}"

        elif action == "flyers":
            last_flyers = max(active_items.get("last_flyers", 0), shared_cooldowns.get("last_flyers", 0))
            base_cd = int(14400 * cd_mult)  # 4 hours base
            passed = max(0, now - last_flyers) if last_flyers > 0 else base_cd
            if passed < base_cd and last_flyers > 0:
                left = base_cd - passed
                hours = left // 3600
                mins = (left % 3600) // 60
                ans_text = f"⏳ Все столбы и остановки уже заклеены рекламой соли! Новая партия листовок через {hours}ч {mins}м."
            else:
                active_items["last_flyers"] = now
                set_user_work_cooldown(user_id, "last_flyers", now)
                record_quest_progress(active_items, "risk_action", now=now)
                should_persist = True

                # 20% risk of cop ambush
                if random.random() < 0.20:
                    ans_text = "🚨 <b>ПРИЁМ!</b> Тебя повязали ППСники за расклейку рекламы наркошопа на двери подъезда майора! Листовки отобрали, дали пизды дубинкой."
                else:
                    base_earned = random.randint(1500, 4500)
                    earned = int(base_earned * night_mult)
                    await add_user_global_balance(db, user_id, board_id, earned)
                    await record_user_transaction(db, user_id, earned, 'work', 'Расклейка солевых стикеров на подъездах')
                    night_note = " <i>(Ночной тариф x1.5!)</i>" if night_mult > 1.0 else ""
                    ans_text = f"🚪 Оклеил 10 подъездов солевой рекламой: заказчик скинул на криптокошелек +{earned} ₪!{night_note}"

        elif action == "microloan":
            last_loan = max(active_items.get("last_microloan", 0), shared_cooldowns.get("last_microloan", 0))
            base_cd = 43200  # 12 hours
            passed = max(0, now - last_loan) if last_loan > 0 else base_cd
            if passed < base_cd and last_loan > 0:
                left = base_cd - passed
                hours = left // 3600
                mins = (left % 3600) // 60
                ans_text = f"⏳ В офисе «БыстроДеньги» пересменка! Новый микрозайм через {hours}ч {mins}м."
            elif int(active_items.get("microloan_debt", 0)) > 0:
                d_amt = int(active_items.get("microloan_debt", 0))
                ans_text = f"❌ В офисе «БыстроДеньги» отказ! Коллекторы требуют закрыть старый долг {d_amt:,} ₪."
            else:
                earned = random.randint(5000, 15000)
                active_items["last_microloan"] = now
                set_user_work_cooldown(user_id, "last_microloan", now)
                current_debt = max(int(active_items.get("microloan_debt", 0)), int(shared_cooldowns.get("microloan_debt", 0)))
                new_debt = current_debt + int(earned * 1.3)
                active_items["microloan_debt"] = new_debt
                set_user_work_cooldown(user_id, "microloan_debt", new_debt)

                await add_user_global_balance(db, user_id, board_id, earned)
                await record_user_transaction(db, user_id, earned, 'work', 'Оформил микрозайм на паспорт бомжа')
                should_persist = True
                ans_text = f"👵 Ты оформил онлайн-займ на паспорт бомжа Михалыча и залутал +{earned:,} ₪! (Долг коллекторам: {new_debt:,} ₪ — списывается автоматически по 20% с положительных смен /work)."

        elif action == "overtime":
            can_use, limit_err = check_flash_ultra_limit(active_items, now=now, user_id=user_id)
            if not can_use:
                ans_text = limit_err
            else:
                work_timers = active_items.setdefault("work_cooldowns", {})
                for _job, _ts in get_user_work_cooldowns(user_id).items():
                    if _ts > work_timers.get(_job, 0):
                        work_timers[_job] = _ts

                on_cd_jobs: list[tuple[int, str, str]] = []
                for jid, jcfg in WORK_VACANCIES.items():
                    jcd = int(jcfg["cooldown_sec"] * cd_mult)
                    jlast = work_timers.get(jid, 0)
                    jpassed = now - jlast
                    if jpassed < jcd:
                        rem = jcd - jpassed
                        on_cd_jobs.append((rem, jid, jcfg["title"].split('/')[0].strip()))

                if not on_cd_jobs:
                    ans_text = "❌ У тебя сейчас нет карьерных смен на кулдауне! Все работы и так свободны."
                else:
                    # Always reset the longest cooldown so a can never feels wasted, plus 1–3 random extra jobs
                    on_cd_jobs.sort(key=lambda item: item[0], reverse=True)
                    roll_count = random.randint(2, 4)
                    pick_count = min(len(on_cd_jobs), roll_count)
                    selected_jobs = [on_cd_jobs[0]]
                    if pick_count > 1 and len(on_cd_jobs) > 1:
                        selected_jobs.extend(random.sample(on_cd_jobs[1:], pick_count - 1))

                    reset_jids: list[str] = []
                    reset_titles: list[str] = []
                    from common.work_engine import relieve_fatigue_shifts, reset_job_timer
                    for _rem, r_jid, r_title in selected_jobs:
                        work_timers[r_jid] = 0
                        set_user_work_cooldown(user_id, r_jid, 0)
                        try:
                            reset_job_timer(user_id, r_jid)
                        except Exception:
                            pass
                        reset_jids.append(r_jid)
                        reset_titles.append(r_title)

                    relieved_shifts = relieve_fatigue_shifts(active_items, count=2, now=now)
                    energy_boost = 0
                    if "energy" in active_items:
                        try:
                            cur_en = float(active_items.get("energy") or 0)
                            if cur_en < 5:
                                energy_boost = random.randint(2, 4)
                                active_items["energy"] = min(5, int(cur_en) + energy_boost)
                        except (TypeError, ValueError):
                            pass

                    remaining_today = record_flash_ultra_use(active_items, now=now, user_id=user_id)
                    should_persist = True
                    titles_str = ", ".join(f"«{t}»" for t in reset_titles)
                    extras = []
                    if relieved_shifts > 0:
                        extras.append(f"сброшена усталость (−{relieved_shifts} смен.)")
                    if energy_boost > 0:
                        extras.append(f"+{energy_boost}⚡ энергии")
                    extra_txt = f" ({', '.join(extras)})" if extras else ""
                    if len(reset_titles) == 1:
                        ans_text = (
                            f"⚡ Ты залпом въебал банку Flash Ultra с таурином! Кулдаун с вакансии {titles_str} мгновенно сброшен{extra_txt}! "
                            f"Бегом на смену! <i>(Осталось банок на сегодня: {remaining_today}/2)</i>"
                        )
                    else:
                        ans_text = (
                            f"⚡ Ты залпом въебал банку Flash Ultra с таурином! Сброшены кулдауны сразу с {len(reset_titles)} вакансий: "
                            f"{titles_str}{extra_txt}! Бегом рубить шекели! <i>(Осталось банок на сегодня: {remaining_today}/2)</i>"
                        )

        elif action == "sell_mother":
            if active_items.get("mother_sold") or shared_cooldowns.get("mother_sold", 0) > 0:
                ans_text = "❌ Ты уже продал мать. Второй раз не получится."
            else:
                active_items["mother_sold"] = True
                set_user_work_cooldown(user_id, "mother_sold", 1)
                await add_user_global_balance(db, user_id, board_id, 8000)
                await record_user_transaction(db, user_id, 8000, 'work', 'Продал мать на органы')
                should_persist = True
                ans_text = "💸 Сделка века! Ты продал мать и получил 8000 Шекелей! Клеймо занесено в твоё Личное Дело и Паспорт."

        if should_persist:
            await db.execute(
                "INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items",
                (user_id, board_id, json.dumps(active_items))
            )
            try:
                async with db.execute("SELECT board_id, active_items FROM Users WHERE user_id = ?", (user_id,)) as cur:
                    all_b_rows = await cur.fetchall()
                for other_b_id, other_a_str in all_b_rows:
                    if other_b_id != board_id:
                        try:
                            other_data = json.loads(other_a_str) if other_a_str else {}
                        except Exception:
                            other_data = {}
                        updated = False
                        for sync_k in ("last_bottles", "last_dumpster", "last_flyers", "last_microloan", "microloan_debt", "mother_sold", "overtime_day", "overtime_uses_today", "last_overtime", "daily_quests"):
                            if sync_k in active_items and other_data.get(sync_k) != active_items[sync_k]:
                                if sync_k == "daily_quests":
                                    merged_dq = _merge_daily_quests_dicts(active_items[sync_k], other_data.get(sync_k))
                                    if merged_dq is not None and other_data.get(sync_k) != merged_dq:
                                        other_data[sync_k] = merged_dq
                                        updated = True
                                else:
                                    other_data[sync_k] = active_items[sync_k]
                                    updated = True
                        if action == "overtime":
                            if not isinstance(other_data.get("work_cooldowns"), dict):
                                other_data["work_cooldowns"] = {}
                            for r_jid in reset_jids:
                                if other_data["work_cooldowns"].get(r_jid) != 0:
                                    other_data["work_cooldowns"][r_jid] = 0
                                    updated = True
                            if "recent_shifts" in active_items and other_data.get("recent_shifts") != active_items["recent_shifts"]:
                                other_data["recent_shifts"] = active_items["recent_shifts"]
                                updated = True
                            if "energy" in active_items and other_data.get("energy") != active_items["energy"]:
                                other_data["energy"] = active_items["energy"]
                                updated = True
                        if updated:
                            await db.execute(
                                "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                                (json.dumps(other_data), user_id, other_b_id)
                            )
            except Exception as _sync_err:
                logger.warning(f"[cb_work_action] Cross-board quest sync failed ({board_id}): {_sync_err}")

    if ans_text:
        if should_persist and action in ("bottles", "dumpster", "flyers"):
            try:
                from common.daily_quests_engine import format_quests_ready_hint
                _q_hint = format_quests_ready_hint(active_items, now=now)
                if _q_hint:
                    ans_text = f"{ans_text}\n{_q_hint}"
            except Exception:
                pass
        clean_toast = re.sub(r'<[^>]+>', '', ans_text)
        try:
            await callback.answer(clean_toast[:190], show_alert=True)
        except Exception:
            try:
                await callback.answer(clean_toast[:100], show_alert=False)
            except Exception:
                pass

    # In-place refresh of the career work card
    if callback.message:
        try:
            from main import _build_work_card
            text, kb = await _build_work_card(user_id, board_id)
            if getattr(callback.message, "photo", None) or getattr(callback.message, "caption", None) is not None:
                await callback.message.edit_caption(caption=text, reply_markup=kb, parse_mode="HTML")
            else:
                await callback.message.edit_text(text=text, reply_markup=kb, parse_mode="HTML")
        except Exception as _card_err:
            if "message is not modified" not in str(_card_err).lower():
                logger.warning(f"[cb_work_action] Work card refresh failed ({board_id}): {_card_err}")



@economy_router.callback_query(F.data == "work_quests")
async def cb_work_quests(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    from common.bot_helpers import check_menu_owner, safe_callback_answer

    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return

    board_id = board_id or "b"
    user_id = callback.from_user.id
    db = await get_pool()
    async with db_transaction(db):
        from common.bot_helpers import _get_user_active_items
        active_items = await _get_user_active_items(db, user_id, board_id)
        active_items = await _load_merged_daily_quests_active_items(db, user_id, board_id, active_items)
        from common.daily_quests_engine import render_quests_text, build_quests_keyboard
        text, _can_claim = render_quests_text(active_items)

    kb = build_quests_keyboard(active_items)

    if callback.message:
        try:
            if getattr(callback.message, "photo", None) or getattr(callback.message, "caption", None) is not None:
                await callback.message.edit_caption(caption=text, reply_markup=kb, parse_mode="HTML")
            else:
                await callback.message.edit_text(text=text, reply_markup=kb, parse_mode="HTML")
        except Exception as _q_err:
            if "message is not modified" not in str(_q_err).lower():
                logger.debug(f"[cb_work_quests] edit skipped ({board_id}): {_q_err}")
    await safe_callback_answer(callback)


@economy_router.callback_query(F.data == "work_claim_quests")
async def cb_work_claim_quests(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    from common.bot_helpers import check_menu_owner, check_user_is_muted, safe_callback_answer
    from common.database import is_shadow_muted as _is_sm_q

    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return

    board_id = board_id or "b"
    user_id = callback.from_user.id
    db = await get_pool()
    if await _is_sm_q(user_id, board_id, db=db):
        await safe_callback_answer(callback)
        return
    if await check_user_is_muted(db, user_id, board_id):
        await safe_callback_answer(callback, "🔇 Ты в муте — премии подождут.", show_alert=True)
        return
    try:
        from common.database import get_isolated_user_ids
        if user_id in await get_isolated_user_ids([user_id], db=db):
            await safe_callback_answer(callback, "🧘 В самоизоляции премии заморожены — выйди через /isolation.", show_alert=True)
            return
    except Exception:
        try:
            async with db.execute(
                "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
                (user_id,),
            ) as iso_c:
                iso_row = await iso_c.fetchone()
                if iso_row and iso_row[0]:
                    await safe_callback_answer(callback, "🧘 В самоизоляции премии заморожены — выйди через /isolation.", show_alert=True)
                    return
        except Exception:
            pass

    ans_text = ""
    async with db_transaction(db):
        from common.bot_helpers import _get_user_active_items
        active_items = await _get_user_active_items(db, user_id, board_id)
        active_items = await _load_merged_daily_quests_active_items(db, user_id, board_id, active_items)
        from common.daily_quests_engine import claim_daily_quests_reward, render_quests_text
        ok, cash, msg, item = claim_daily_quests_reward(active_items)
        if ok:
            rescue_stranded_inventory_lootboxes(active_items)
            _grant_canonical_quest_reward_item(active_items, item)
            await add_user_global_balance(db, user_id, board_id, cash)
            await record_user_transaction(db, user_id, cash, 'work', 'Премия от Абу за наряд дня')
            await db.execute(
                "INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items",
                (user_id, board_id, json.dumps(active_items))
            )
            await _sync_daily_quests_cross_board(db, user_id, board_id, active_items)
            if item in ("trash_lootbox", "lootbox_trash", "gold_safe", "lootbox_gold", "whale_safe", "lootbox_whale"):
                from common.bot_helpers import sync_cross_board_combat_state
                await sync_cross_board_combat_state(
                    db, user_id, board_id, active_items,
                    keys=("lootbox_trash", "lootbox_gold", "lootbox_whale", "inventory"),
                )
            ans_text = "🎉 Премия от Абу успешно получена!"
        else:
            ans_text = msg

    try:
        clean_toast = re.sub(r'<[^>]+>', '', ans_text)
        await safe_callback_answer(callback, clean_toast[:190], show_alert=True)
    except Exception:
        pass

    # In-place refresh of quests view
    from common.daily_quests_engine import build_quests_keyboard
    text, _can_claim = render_quests_text(active_items)
    kb = build_quests_keyboard(active_items)
    if callback.message:
        try:
            if getattr(callback.message, "photo", None) or getattr(callback.message, "caption", None) is not None:
                await callback.message.edit_caption(caption=text, reply_markup=kb, parse_mode="HTML")
            else:
                await callback.message.edit_text(text=text, reply_markup=kb, parse_mode="HTML")
        except Exception as _cq_err:
            if "message is not modified" not in str(_cq_err).lower():
                logger.debug(f"[cb_work_claim_quests] edit skipped ({board_id}): {_cq_err}")

# ====================
# INTERACTIVE COMMANDS
# ====================

async def get_reply_target(message: types.Message):
    if not message.reply_to_message:
        return None
    try:
        db = await get_pool()
        async with db.execute(
            "SELECT author_id FROM PostCopies JOIN Posts ON PostCopies.post_num = Posts.post_num WHERE recipient_id = ? AND message_id = ?",
            (message.chat.id, message.reply_to_message.message_id)
        ) as c:
            row = await c.fetchone()
            if row:
                return row[0]
    except Exception:
        pass
    return None

# ====================
# HEIST (AI ОГРАБЛЕНИЕ)
# ====================
@economy_router.message(Command("ai_heist", "ai_rob"))
async def cmd_heist(message: types.Message, board_id: str | None = None):
    if not board_id:
        board_id = "b"
    user_id = message.from_user.id
    target_message = message.reply_to_message
    if not target_message:
        await message.reply("❌ Сделай Reply на сообщение того, кого хочешь ограбить.\nПример: <code>/ai_heist Я тихо пробираюсь в его комнату</code>", parse_mode="HTML")
        return

    raw_text = message.text or message.caption or ""
    parts = raw_text.split(maxsplit=1)
    if len(parts) < 2:
        await message.reply("⚠️ <b>Использование:</b> <code>/ai_heist [как именно ты грабишь]</code>\nПример: <i>/ai_heist Я крадусь в носках по ковру и тащу кошелек</i>", parse_mode="HTML")
        return

    target_id = None
    try:
        target_id = await get_reply_target(message)
    except Exception:
        pass

    if not target_id or target_id == user_id:
        await message.reply("❌ Нельзя ограбить самого себя (или цель не найдена).")
        return

    from shared_state import (
        get_combat_cooldown_remaining, set_combat_cooldown,
        get_victim_rob_cooldown_remaining, set_victim_rob_cooldown
    )
    rem_cd = get_combat_cooldown_remaining(user_id)
    if rem_cd > 0:
        await message.reply(f"⏳ <b>Руки ещё трясутся после прошлого налёта!</b> Подожди <b>{int(rem_cd)} сек</b>.", parse_mode="HTML")
        return

    rem_victim = get_victim_rob_cooldown_remaining(target_id)
    if rem_victim > 0:
        rem_m = rem_victim // 60 + 1
        await message.reply(f"🛡️ <b>Жертва ещё отходит от прошлого нападения!</b> Подожди <b>{int(rem_m)} мин</b>.", parse_mode="HTML")
        return

    db = await get_pool()
    from common.bot_helpers import _get_user_active_items

    # Check mute — shadow mute (silent) + DB mute
    from common.database import is_shadow_muted as _sm_heist
    from common.bot_helpers import check_user_is_muted
    if await _sm_heist(user_id, board_id, db=db):
        return
    if await check_user_is_muted(db, user_id, board_id):
        await message.reply("🔇 <b>В муте грабить нельзя — сиди тихо.</b>", parse_mode="HTML")
        return

    # Cross-board self-isolation guard on BOTH caller & target (before spending knife/CD/DM)
    heist_iso_ids: set[int] = set()
    try:
        from common.database import get_isolated_user_ids
        heist_iso_ids.update(await get_isolated_user_ids([user_id, target_id], db=db))
    except Exception:
        try:
            async with db.execute(
                "SELECT user_id FROM Users WHERE user_id IN (?, ?) AND COALESCE(is_isolated, 0) = 1 GROUP BY user_id",
                (user_id, target_id),
            ) as iso_c:
                for row_i in await iso_c.fetchall():
                    if row_i and row_i[0]:
                        heist_iso_ids.add(int(row_i[0]))
        except Exception:
            pass
    try:
        import shared_state
        bd = getattr(shared_state, "board_data", {}) or {}
        u_settings = bd.get(board_id, {}).get("user_settings", {})
        for uid_check in (user_id, target_id):
            if isinstance(u_settings.get(uid_check), dict) and u_settings[uid_check].get("is_isolated"):
                heist_iso_ids.add(uid_check)
    except Exception:
        pass
    if user_id in heist_iso_ids:
        await message.reply("🧘 <b>В самоизоляции грабить нельзя.</b> Выйди через <code>/isolation</code>.", parse_mode="HTML")
        return
    if target_id in heist_iso_ids:
        await message.reply("🧘 <b>Цель в самоизоляции.</b> Анон недоступен — заточка сохранена.", parse_mode="HTML")
        return

    active_items = await _get_user_active_items(db, user_id, board_id)
    if not active_items.get("knife_gun"):
        await message.reply("🔪 У тебя нет Заточки! Купи её в /shop перед тем, как идти на дело.")
        return

    # Beginner protection check
    async with db.execute("SELECT posts_count FROM Users WHERE user_id = ? AND board_id = ?", (target_id, board_id)) as c:
        row = await c.fetchone()
        t_posts = row[0] if row and row[0] else 0
    if t_posts < 50:
        await message.reply("🔰 <b>ИММУНИТЕТ НОВИЧКА!</b> У цели меньше 50 постов на борде.", parse_mode="HTML")
        return

    set_combat_cooldown(user_id, 180)

    # Sanitize user plan to prevent prompt injection
    raw_plan = parts[1][:200].strip()
    clean_plan = re.sub(r'[\'\"\{\}\[\]\<\>\\]', ' ', raw_plan).strip()

    # Check target defenses
    t_items = await _get_user_active_items(db, target_id, board_id)
    now_ts = int(time.time())
    from common.bot_helpers import _coerce_finite_ts, sync_cross_board_combat_state
    from common.db_pool import db_transaction

    if t_items.get("pepperspray_charges", 0) > 0:
        async with db_lock:
            async with db_transaction(db):
                t_items = await _get_user_active_items(db, target_id, board_id)
                active_items = await _get_user_active_items(db, user_id, board_id)
                if t_items.get("pepperspray_charges", 0) > 0:
                    t_items["pepperspray_charges"] -= 1
                    active_items["peppersprayed_until"] = now_ts + 3600
                    active_items["knife_gun"] = False
                    await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?", (json.dumps(active_items), user_id, board_id))
                    await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?", (json.dumps(t_items), target_id, board_id))
                    await sync_cross_board_combat_state(db, user_id, board_id, active_items)
                    await sync_cross_board_combat_state(db, target_id, board_id, t_items)
        await message.reply("🧯 <b>СТРУЯ В ЕБАЛО!</b> Жертва применила перцовый баллончик! Глаза залиты на 1 час, заточка сломана!", parse_mode="HTML")
        return

    t_tinfoil_ts = max(_coerce_finite_ts(t_items.get("tinfoil_hat")), _coerce_finite_ts(t_items.get("tinfoil_until")))
    if t_tinfoil_ts > now_ts:
        async with db_lock:
            async with db_transaction(db):
                t_items = await _get_user_active_items(db, target_id, board_id)
                active_items = await _get_user_active_items(db, user_id, board_id)
                destroyed, _, _, _ = apply_tinfoil_damage(t_items, now_ts, hours_damage=4.0, burn_chance=0.15)
                active_items["knife_gun"] = False
                await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?", (json.dumps(active_items), user_id, board_id))
                await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?", (json.dumps(t_items), target_id, board_id))
                await sync_cross_board_combat_state(db, user_id, board_id, active_items)
                await sync_cross_board_combat_state(db, target_id, board_id, t_items)
        foil_msg = "Шапочка жертвы спасла её, но сгорела дотла!" if destroyed else "Шапочка из фольги отразила твой налёт!"
        await message.reply(f"👽 <b>ШАПОЧКА ИЗ ФОЛЬГИ!</b> {foil_msg} Заточка сломана!", parse_mode="HTML")
        return

    await message.reply("🤖 <i>Отправляем твой план ИИ-Судье...</i>", parse_mode="HTML")

    try:
        from common.token_pool import groq_pool
        from common.text_utils import clean_ai_thinking
        from common.secret_redaction import secret_fingerprint
        prompt = (
            "Ты — строгий, саркастичный ИИ-судья имиджборды. Игрок пытается ограбить другого игрока.\n"
            f"План: {clean_plan}\n"
            "Оцени реалистичность и юмор плана. Строго верни JSON без markdown: {\"score\": 0.0-1.0, \"narrative\": \"Комментарий на 2 предложения.\"}"
        )
        groq_models = (
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
        )
        first_token = groq_pool.get_token()
        tokens_to_try: list[str] = []
        if first_token:
            tokens_to_try.append(first_token)
            for extra_tok in (groq_pool.get_all_active_tokens() or []):
                if extra_tok and extra_tok not in tokens_to_try:
                    tokens_to_try.append(extra_tok)
        else:
            env_token = os.getenv("GROQ_API_KEY")
            if env_token:
                tokens_to_try.append(env_token)

        def _parse_judge_json(raw_text: str) -> dict | None:
            cleaned = re.sub(r"<think>.*?</think>", "", raw_text or "", flags=re.DOTALL)
            if "<think>" in cleaned:
                cleaned = re.sub(r"<think>.*", "", cleaned, flags=re.DOTALL)
            cleaned = clean_ai_thinking(cleaned).strip()
            if "```" in cleaned:
                match = re.search(r"```(?:json)?(.*?)```", cleaned, re.DOTALL)
                if match:
                    cleaned = match.group(1).strip()
            json_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
            if json_match:
                cleaned = json_match.group(0).strip()
            if not cleaned:
                return None
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and "score" in parsed:
                return parsed
            return None

        result = None
        if tokens_to_try:
            from summarize import get_shared_http_client
            client = get_shared_http_client()
            banned_groq_keys: set[str] = set()
            for model_name in groq_models:
                model_tokens = [t for t in tokens_to_try if t not in banned_groq_keys][:2]
                if not model_tokens:
                    break
                for token in model_tokens:
                    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                    data = {
                        "model": model_name,
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": 4096,
                        "temperature": 0.7,
                    }
                    try:
                        resp = await client.post(
                            "https://api.groq.com/openai/v1/chat/completions",
                            headers=headers,
                            json=data,
                            timeout=50.0,
                        )
                        if resp.status_code == 400:
                            err_txt = str(getattr(resp, "text", "") or "")
                            err_low = err_txt.lower()
                            if any(k in err_low for k in ("max_tokens", "max_completion_tokens", "max completion tokens")):
                                retry_data = dict(data)
                                m_cap = re.search(
                                    r"(?:less than or equal to|<=|at most|maximum[^0-9]{0,20}|exceeds[^0-9]{0,20})\s*(\d+)",
                                    err_low,
                                )
                                if (
                                    m_cap
                                    and 1 <= int(m_cap.group(1)) < data["max_tokens"]
                                    and not any(u in err_low for u in ("unsupported", "unknown", "unrecognized", "not allowed"))
                                ):
                                    retry_data["max_tokens"] = int(m_cap.group(1))
                                else:
                                    retry_data.pop("max_tokens", None)
                                logger.warning(
                                    f"⚠️ [Economy] Groq 400 max_tokens on {model_name}; "
                                    f"retrying with max_tokens={retry_data.get('max_tokens', '<omitted>')}"
                                )
                                resp = await client.post(
                                    "https://api.groq.com/openai/v1/chat/completions",
                                    headers=headers,
                                    json=retry_data,
                                    timeout=50.0,
                                )
                        if resp.status_code == 200:
                            raw_json = resp.json()["choices"][0]["message"]["content"]
                            parsed = _parse_judge_json(raw_json)
                            if parsed is not None:
                                result = parsed
                                break
                            logger.warning(f"⚠️ [Economy] Groq rob judge ({model_name}) returned unparseable JSON.")
                        elif resp.status_code == 429:
                            groq_pool.penalize_token(token, 120.0, model=model_name)
                            logger.warning(f"⚠️ [Economy] Groq 429 on {model_name}; switching key/model.")
                        elif resp.status_code in (401, 403):
                            groq_pool.ban_token(token)
                            banned_groq_keys.add(token)
                            logger.warning(f"⚠️ [Economy] Groq key {secret_fingerprint(token)} rejected ({resp.status_code}); banning.")
                        elif resp.status_code == 404:
                            groq_pool.penalize_token(token, 600.0, model=model_name)
                            logger.warning(f"⚠️ [Economy] Groq model {model_name} returned 404; skipping model.")
                            break
                        else:
                            logger.warning(f"⚠️ [Economy] Groq rob judge ({model_name}) HTTP {resp.status_code}.")
                    except Exception as e:
                        logger.warning(f"⚠️ [Economy] Groq rob judge ({model_name}) request failed: {e}")
                if result is not None:
                    break

        if result is None and not (os.environ.get("PYTEST_CURRENT_TEST") and not tokens_to_try):
            try:
                from summarize import dispatch_llm_completion
                fallback_raw = await dispatch_llm_completion(
                    "Ты — строгий, саркастичный ИИ-судья имиджборды. Оцени реалистичность и юмор плана ограбления. "
                    "Строго верни JSON без markdown: {\"score\": 0.0-1.0, \"narrative\": \"Комментарий на 2 предложения.\"}",
                    f"План: {clean_plan}",
                    model_preference="default",
                    output_format="json",
                )
                if fallback_raw:
                    result = _parse_judge_json(fallback_raw)
            except Exception as fb_err:
                logger.warning(f"⚠️ [Economy] Fallback LLM rob judge failed: {fb_err}")

        if not result:
            result = {"score": random.uniform(0.1, 0.85), "narrative": "ИИ-судья бухой и не ответил — кидаем монетку на удачу."}

        score = float(result.get("score", 0.0))
        narrative = str(result.get("narrative", "Что-то пошло не так."))
        safe_narrative = html.escape(narrative)

        if score > 0.7:
            stolen = 0
            heist_notify_robber_anon = None
            lost_knife = False
            async with db_lock:
                async with db_transaction(db):
                    active_items = await _get_user_active_items(db, user_id, board_id)
                    if not active_items.get("knife_gun"):
                        lost_knife = True
                    else:
                        t_balance = await get_user_global_balance(db, target_id)
                        if t_balance > 0:
                            stolen = min(int(t_balance * 0.3), 1000)
                            if stolen > 0:
                                ok, _ = await deduct_user_global_balance(db, target_id, board_id, stolen)
                                if ok:
                                    active_items["knife_gun"] = False
                                    await add_user_global_balance(db, user_id, board_id, stolen)
                                    from common.anon_identity import generate_anon_name
                                    robber_anon = generate_anon_name(user_id)
                                    victim_anon = generate_anon_name(target_id)
                                    await record_user_transaction(db, target_id, -stolen, 'heist', f'Теневое ограбление аноном {robber_anon}')
                                    await record_user_transaction(db, user_id, stolen, 'heist', f'Успешный heist у анона {victim_anon}')
                                    await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?", (json.dumps(active_items), user_id, board_id))
                                    await sync_cross_board_combat_state(db, user_id, board_id, active_items)
                                    set_victim_rob_cooldown(target_id, 1800)
                                    heist_notify_robber_anon = robber_anon
                                else:
                                    stolen = 0
            if lost_knife:
                await message.reply("🔪 Твоя заточка уже потерялась во время подготовки!")
                return

            if stolen > 0 and heist_notify_robber_anon:
                try:
                    await message.bot.send_message(
                        target_id,
                        f"🔪 <b>НА ТЕБЯ СОВЕРШЕНО AI-ОГРАБЛЕНИЕ В /{board_id}/!</b>\n"
                        f"Анон {heist_notify_robber_anon} обчистил твои карманы на <b>{stolen} ₪</b> через <code>/ai_heist</code>!\n"
                        f"🛡️ Купи перцовый баллончик или броню в <code>/shop</code> для защиты.",
                        parse_mode="HTML"
                    )
                except Exception as _dm_err:
                    if type(_dm_err).__name__ == "TelegramForbiddenError":
                        logger.debug(f"[cmd_heist] Victim DM blocked ({board_id}): {_dm_err}")
                    else:
                        logger.warning(f"[cmd_heist] Victim DM failed ({board_id}): {_dm_err}")

            if stolen > 0:
                await message.reply(f"✅ <b>УСПЕХ! (Оценка ИИ: {int(score*100)}/100)</b>\n<i>{safe_narrative}</i>\n\n💸 Ты виртуозно украл <b>{stolen} ₪</b>!", parse_mode="HTML")
            else:
                await message.reply(f"✅ <b>УСПЕХ! (Оценка ИИ: {int(score*100)}/100)</b>\n<i>{safe_narrative}</i>\n\n💸 Но карманы жертвы оказались пусты.", parse_mode="HTML")
        else:
            # Пативэн
            import main
            if hasattr(main, 'apply_regular_mute'):
                await main.apply_regular_mute(user_id, board_id, 1800)
            await message.reply(f"❌ <b>ПРОВАЛ! (Оценка ИИ: {int(score*100)}/100)</b>\n<i>{safe_narrative}</i>\n\n🚓 План оказался тупым. За тобой выехал Пативэн (мут на 30 мин)!", parse_mode="HTML")

    except Exception as e:
        logger.warning(f"[cmd_heist] Error during heist: {e}", exc_info=True)
        await message.reply("❌ Ошибка при ограблении. Попробуй позже.")


# Note: Active /partyvan handler is registered on main.dp with full board announcements & protections
async def cmd_partyvan(message: types.Message, board_id: str | None = None):
    board_id = board_id or "b"
    user_id = message.from_user.id
    target_id = await get_reply_target(message)
    if not target_id:
        await message.reply("Нужно сделать Reply на пост того, за кем высылаем Пативэн!")
        return
    if target_id == user_id:
        await message.reply("Нельзя вызвать Пативэн на самого себя, шиз.")
        return

    db = await get_pool()
    async with db.execute("SELECT posts_count FROM Users WHERE user_id=? AND board_id=?", (target_id, board_id)) as cursor:
        target_row = await cursor.fetchone()
        if target_row and target_row[0] is not None and target_row[0] < 50:
            await message.reply("🔰 <b>ИММУНИТЕТ НОВИЧКА!</b>\nЦель защищена от доносов ОМОНа (менее 50 постов на борде). Дай человеку освоиться!", parse_mode="HTML")
            return
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id)) as c:
        row = await c.fetchone()
        active_items_str = row[0] if row and row[0] else "{}"
    try:
        active_items = json.loads(active_items_str)
    except Exception:
        active_items = {}

    if not active_items.get("partyvan_gun"):
        await message.reply("У тебя нет доступа к вызову Пативэна! Купи его в /shop.")
        return

    from shared_state import count_active_attacker_effects, register_attacker_effect
    # Защита от спама: максимум 2 активных вызова ОМОНа от одного автора
    if count_active_attacker_effects("partyvan_gun", user_id) >= 2:
        await message.reply(
            "🚔 <b>Лимит активных вызовов!</b>\n"
            "По твоим доносам уже отбывают срок 2 анона в КПЗ.\n"
            "Подожди освобождения хотя бы одного, прежде чем вызывать новый пативэн.\n"
            "Рация осталась в твоем рюкзаке.",
            parse_mode="HTML"
        )
        return

    # Защита от спама дебаффами: на аноне может быть только 1 активный дебафф (кроме говна)
    try:
        import main
        is_neut_fn = getattr(main, 'is_target_neutralized', None)
        if is_neut_fn:
            is_neut, reason = await is_neut_fn(target_id, board_id, db)
            if is_neut:
                await message.reply(
                    f"🚔 <b>Вызов отменен:</b> Эта цель УЖЕ {reason}!\n"
                    f"ОМОН не выезжает по лежачим анонам (макс. 1 активный дебафф).\n"
                    f"Рация осталась в твоем рюкзаке.",
                    parse_mode="HTML"
                )
                return
    except Exception:
        pass

    now = int(time.time())
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (target_id, board_id)) as c:
        row = await c.fetchone()
        target_items_str = row[0] if row and row[0] else "{}"
    try:
        target_items = json.loads(target_items_str)
    except Exception:
        target_items = {}

    if target_items.get("tinfoil_hat", 0) > now:
        active_items["partyvan_gun"] = False
        async with db_lock:
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(active_items), user_id, board_id))
            await db.commit()

        target_msg = f"👽 Анон <b>[{get_anon_id(user_id)}]</b> попытался вызвать на тебя Пативэн, но Шапочка из фольги скрыла твои координаты!"
        try: await message.bot.send_message(target_id, target_msg, parse_mode="HTML")
        except Exception: pass
        try: await message.delete()
        except Exception: pass
        return

    active_items["partyvan_gun"] = False

    try:
        import main
        apply_regular_mute = getattr(main, 'apply_regular_mute', None)
        board_data = getattr(main, 'board_data', None)
        storage_lock = getattr(main, 'storage_lock', None)
        if storage_lock and board_data is not None:
            async with storage_lock:
                if board_id in board_data and 'mutes' in board_data[board_id]:
                    board_data[board_id]['mutes'][target_id] = datetime.now(UTC) + timedelta(seconds=12*3600)
        if apply_regular_mute:
            await apply_regular_mute(target_id, board_id, 12*3600)
    except Exception:
        pass

    async with db_lock:
        await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                         (json.dumps(active_items), user_id, board_id))
        await db.commit()
    register_attacker_effect("partyvan_gun", user_id, target_id, 12 * 3600)

    try:
        await message.bot.send_message(
            target_id,
            "🚔 <b>ВНИМАНИЕ! РАБОТАЕТ ОМОН!</b>\nЗа тобой выехал Пативэн (вызван кем-то из анонов).\nТы запакован в бобик и улетаешь в мут на 12 часов.",
            parse_mode="HTML"
        )
    except Exception: pass
    try:
        await message.bot.send_message(
            user_id,
            f"🚔 Пативэн успешно выслан за Аноном <b>[{get_anon_id(target_id)}]</b>!",
            parse_mode="HTML"
        )
    except Exception: pass
    try:
        await message.delete()
    except Exception:
        pass

# Note: Active /shit handler is registered on main.dp with tinfoil bounce & debuff phrases
async def cmd_shit(message: types.Message, board_id: str | None = None):
    board_id = board_id or "b"
    user_id = message.from_user.id
    target_id = await get_reply_target(message)
    if not target_id:
        await message.reply("Нужно сделать Reply на пост жертвы!")
        return
    if target_id == user_id:
        await message.reply("Ты и так говно.")
        return

    db = await get_pool()
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id)) as c:
        row = await c.fetchone()
        active_items_str = row[0] if row and row[0] else "{}"
    try:
        active_items = json.loads(active_items_str)
    except Exception:
        active_items = {}

    if not active_items.get("shit_gun"):
        await message.reply("У тебя нет говна в карманах! Купи его в /shop.")
        return

    from shared_state import count_active_attacker_effects, register_attacker_effect
    # Защита от спама: максимум 2 активных обмазанных жертвы от одного автора
    if count_active_attacker_effects("shit_gun", user_id) >= 2:
        await message.reply(
            "🐒 <b>Лимит активных бросков!</b>\n"
            "Ты уже обмазал говном 2 анонов одновременно.\n"
            "Подожди, пока хотя бы один отмоется, прежде чем кидать снова.\n"
            "Кусок говна остался в твоих карманах.",
            parse_mode="HTML"
        )
        return

    active_items["shit_gun"] = False
    now = int(time.time())

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (target_id, board_id)) as c:
        row = await c.fetchone()
        target_items_str = row[0] if row and row[0] else "{}"
    try:
        target_items = json.loads(target_items_str)
    except Exception:
        target_items = {}

    if target_items.get("tinfoil_hat", 0) > now:
        # Bounce 100% due to tinfoil
        bounce = True
    else:
        bounce = random.random() < 0.20

    final_target = user_id if bounce else target_id

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (final_target, board_id)) as c:
        row = await c.fetchone()
        final_items_str = row[0] if row and row[0] else "{}"
    try:
        final_items = json.loads(final_items_str)
    except Exception:
        final_items = {}

    duration_sec = random.randint(3600, 10800)
    dur_h = duration_sec // 3600
    dur_m = (duration_sec % 3600) // 60
    dur_str = f"{dur_h}ч {dur_m}мин" if dur_m else f"{dur_h}ч"

    final_items["shit_until"] = int(time.time()) + duration_sec

    async with db_lock:
        if bounce:
            final_items["shit_gun"] = False # they consume the item when throwing
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(final_items), user_id, board_id))
        else:
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(active_items), user_id, board_id))
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(final_items), target_id, board_id))
        await db.commit()
    register_attacker_effect("shit_gun", user_id, final_target, duration_sec)

    if bounce:
        try:
            await message.bot.send_message(
                user_id,
                f"🐒 Ты попытался метнуть говно, но ветер дунул в лицо! Ты сам обмазан говном на {dur_str} 💩",
                parse_mode="HTML"
            )
        except Exception: pass
    else:
        try:
            await message.bot.send_message(
                target_id,
                f"🐒 В тебя метнули кусок говна! Ты обмазан говном на {dur_str} 💩",
                parse_mode="HTML"
            )
        except Exception: pass
        try:
            await message.bot.send_message(
                user_id,
                f"🐒 Ты успешно метнул кусок говна в Анона <b>[{get_anon_id(target_id)}]</b>!",
                parse_mode="HTML"
            )
        except Exception: pass
    try:
        await message.delete()
    except Exception:
        pass

# Note: Active /rob handler is registered on main.dp with knife item & Wasserman vest protection
async def cmd_rob(message: types.Message, board_id: str | None = None):
    board_id = board_id or "b"
    user_id = message.from_user.id
    target_id = await get_reply_target(message)
    if not target_id:
        await message.reply("Нужно сделать Reply на пост жертвы!")
        return
    if target_id == user_id:
        await message.reply("Нельзя ограбить самого себя.")
        return

    from shared_state import (
        get_target_grief_protection_remaining, register_target_attack, set_combat_cooldown
    )
    rem = get_target_grief_protection_remaining(target_id)
    if rem > 0:
        rem_min = rem // 60
        rem_sec = rem % 60
        time_str = f"{rem_min}м {rem_sec}с" if rem_min > 0 else f"{rem_sec}с"
        await message.reply(
            f"🛡️ <b>ИММУНИТЕТ ЦЕЛИ ОТ ГРИФЕРСТВА!</b>\n\n"
            f"Анон еще отходит от предыдущей разборки и находится под защитой борды.\n"
            f"Повторное нападение на этого анона возможно через <b>{time_str}</b>.\n"
            f"<i>(Заточка сохранена)</i>",
            parse_mode="HTML"
        )
        return

    db = await get_pool()
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id)) as c:
        row = await c.fetchone()
        active_items_str = row[0] if row and row[0] else "{}"
    try: active_items = json.loads(active_items_str)
    except Exception: active_items = {}

    if not active_items.get("knife_gun"):
        await message.reply("У тебя нет заточки! Купи её в /shop.")
        return

    async with db.execute("SELECT balance, active_items FROM Users WHERE user_id = ? AND board_id = ?", (target_id, board_id)) as c:
        row = await c.fetchone()
        target_balance = row[0] if row and row[0] else 0
        target_items_str = row[1] if row and row[1] else "{}"
    try: target_items = json.loads(target_items_str)
    except Exception: target_items = {}

    if target_balance < 500:
        await message.reply(
            f"🛡️ <b>ЗАЩИТА НИЩИХ СЫЧЕЙ!</b>\n\n"
            f"У жертвы в карманах всего <code>{int(target_balance)} ₪</code> (меньше 500 ₪)!\n"
            f"Грабить нищих и опущенных сычей на ТГАЧе западло. Ты побрезговал марать руки, заточка осталась при тебе.",
            parse_mode="HTML"
        )
        return

    active_items["knife_gun"] = False
    register_target_attack(target_id)
    set_combat_cooldown(user_id, 180)

    now = int(time.time())
    if target_items.get("tinfoil_hat", 0) > now:
        # Tinfoil blocks the attack
        destroyed, left_h, left_m, _ = apply_tinfoil_damage(target_items, now, hours_damage=4.0, burn_chance=0.15)
        pct = random.uniform(0.1, 0.3)
        user_balance = 0
        async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id)) as c:
            row = await c.fetchone()
            if row and row[0]:
                user_balance = row[0]
        loss = min(int(user_balance * pct), 100000)
        robber_hash = get_anon_id(user_id)
        target_hash = get_anon_id(target_id)
        async with db_lock:
            if loss > 0:
                await db.execute("UPDATE Users SET balance = balance - ? WHERE user_id = ? AND board_id = ?", (loss, user_id, board_id))
                await db.execute("UPDATE Users SET balance = balance + ? WHERE user_id = ? AND board_id = ?", (loss, target_id, board_id))
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(active_items), user_id, board_id))
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(target_items), target_id, board_id))
            await db.commit()

        loss_str = f"{loss:,} ₪"
        if destroyed:
            attacker_msg = (
                f"🤕 <b>ОСЕЧКА ПРИ ОГРАБЛЕНИИ!</b>\n\n"
                f"Ты попытался ограбить Анона [<code>{target_hash}</code>], но у него оказалась <b>Шапочка из фольги</b>!\n"
                f"Ты в панике порезался собственной заточкой и обронил <b>{loss_str}</b>, которые перешли в карман жертвы.\n"
                f"🔥 Шапочка жертвы сгорела дотла, но твоя заточка сломалась. Загляни в /shop за новой!"
            )
            target_msg = (
                f"🛡 <b>Твоя Шапочка из фольги защитила тебя от ограбления Аноном [<code>{robber_hash}</code>]!</b>\n\n"
                f"Неудачливый грабитель обронил <b>{loss_str}</b>, которые перешли в твой карман.\n"
                f"🔥 От мощного удара твоя Шапочка <b>сгорела дотла</b>! Загляни в /shop, чтобы купить новую защиту."
            )
        else:
            attacker_msg = (
                f"🤕 <b>ОСЕЧКА ПРИ ОГРАБЛЕНИИ!</b>\n\n"
                f"Ты попытался ограбить Анона [<code>{target_hash}</code>], но у него оказалась <b>Шапочка из фольги</b>!\n"
                f"Ты в панике порезался собственной заточкой и обронил <b>{loss_str}</b>, которые перешли в карман жертвы.\n"
                f"🔪 Твоя заточка сломалась о фольгу. Загляни в /shop за новым оружием!"
            )
            target_msg = (
                f"🛡 <b>Твоя Шапочка из фольги защитила тебя от ограбления Аноном [<code>{robber_hash}</code>]!</b>\n\n"
                f"Неудачливый грабитель обронил <b>{loss_str}</b>, которые перешли в твой карман.\n"
                f"ℹ️ Фольга помялась (-4ч прочности, осталось {left_h}ч {left_m}мин защиты)."
            )

        try: await message.bot.send_message(user_id, attacker_msg, parse_mode="HTML")
        except Exception: pass
        try: await message.bot.send_message(target_id, target_msg, parse_mode="HTML")
        except Exception: pass
        try: await message.delete()
        except Exception: pass
        return

    pct = random.uniform(0.1, 0.3)
    max_cap = 3000 if target_balance >= 10000 else (2000 if target_balance >= 5000 else 1000)
    stolen = min(target_balance, max(1, min(int(target_balance * pct), max_cap)))
    if target_balance <= 0:
        async with db_lock:
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(active_items), user_id, board_id))
            await db.commit()
        try: await message.bot.send_message(user_id, "🔪 У жертвы нет шекелей! Ты зря потратил заточку.", parse_mode="HTML")
        except Exception: pass
        try: await message.delete()
        except Exception: pass
        return

    async with db_lock:
        async with db.execute(
            "UPDATE Users SET balance = balance - ? WHERE user_id = ? AND board_id = ? AND balance >= ?",
            (stolen, target_id, board_id, stolen)
        ) as cursor:
            rowcount = getattr(cursor, "rowcount", None)
        robbed = (rowcount == 1) if isinstance(rowcount, int) else True
        await db.execute("UPDATE Users SET balance = balance + ?, active_items = ? WHERE user_id = ? AND board_id = ?",
                         (stolen if robbed else 0, json.dumps(active_items), user_id, board_id))

    if not robbed:
        try: await message.bot.send_message(user_id, "🔪 Пока ты замахивался, у жертвы кончились шекели. Заточка потрачена впустую.", parse_mode="HTML")
        except Exception: pass
        try: await message.delete()
        except Exception: pass
        return

    robber_hash = get_anon_id(user_id)
    target_hash = get_anon_id(target_id)
    try:
        await message.bot.send_message(
            target_id,
            f"🔪 <b>ТЕБЯ ОГРАБИЛ АНОН [<code>{robber_hash}</code>] В /{board_id}/!</b>\n\n"
            f"Грабитель с заточкой украл у тебя <b>{stolen:,} ₪</b>!\n\n"
            f"🛡️ <b>Совет по самообороне:</b> загляни в <b>/shop</b> и купи средства защиты (Шапочку из фольги, бронежилет), чтобы обезопасить свои шекели, или заточку для мести!",
            parse_mode="HTML"
        )
    except Exception: pass
    try:
        await message.bot.send_message(
            user_id,
            f"🔪 Ограбление прошло успешно! Ты отжал у Анона [<code>{target_hash}</code>] <b>{stolen:,} ₪</b>.",
            parse_mode="HTML"
        )
    except Exception: pass
    try: await message.delete()
    except Exception: pass

# Note: Active /curse handler is registered on main.dp with laxative diarrhea AI rewrite & debuff phrases
async def cmd_curse(message: types.Message, board_id: str | None = None):
    board_id = board_id or "b"
    user_id = message.from_user.id
    target_id = await get_reply_target(message)
    if not target_id:
        await message.reply("Нужно сделать Reply на пост жертвы!")
        return
    if target_id == user_id:
        await message.reply("Сам себе слабительное?")
        return

    db = await get_pool()
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id)) as c:
        row = await c.fetchone()
        active_items_str = row[0] if row and row[0] else "{}"
    try: active_items = json.loads(active_items_str)
    except Exception: active_items = {}

    if not active_items.get("laxative_gun"):
        await message.reply("У тебя нет слабительного! Купи его в /shop.")
        return

    from shared_state import count_active_attacker_effects, register_attacker_effect
    # Защита от спама: максимум 2 активных проклятия от одного автора
    if count_active_attacker_effects("laxative_gun", user_id) >= 2:
        await message.reply(
            "🚽 <b>Лимит активных проклятий!</b>\n"
            "Ты уже отравил слабительным 2 анонов одновременно.\n"
            "Подожди окончания действия эффекта у жертв, прежде чем подливать снова.\n"
            "Слабительное осталось в твоем рюкзаке.",
            parse_mode="HTML"
        )
        return

    # Защита от спама дебаффами: на аноне может быть только 1 активный дебафф (кроме говна)
    try:
        import main
        is_neut_fn = getattr(main, 'is_target_neutralized', None)
        if is_neut_fn:
            is_neut, reason = await is_neut_fn(target_id, board_id, db)
            if is_neut:
                await message.reply(
                    f"🚽 <b>Защита от спама:</b> У этой цели УЖЕ активен дебафф ({reason})!\n"
                    f"На аноне может быть только 1 активный дебафф (кроме броска говна).\n"
                    f"Слабительное осталось в твоем рюкзаке.",
                    parse_mode="HTML"
                )
                return
    except Exception:
        pass

    active_items["laxative_gun"] = False
    now = int(time.time())

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (target_id, board_id)) as c:
        row = await c.fetchone()
        target_items_str = row[0] if row and row[0] else "{}"
    try: target_items = json.loads(target_items_str)
    except Exception: target_items = {}

    if target_items.get("tinfoil_hat", 0) > now:
        active_items["laxative_gun"] = False
        async with db_lock:
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(active_items), user_id, board_id))
            await db.commit()

        attacker_msg = "🚽 Твоё проклятие отскочило от Шапочки из фольги жертвы! Своё слабительное ты потратил впустую."
        target_msg = f"👽 Анон <b>[{get_anon_id(user_id)}]</b> попытался подсыпать тебе слабительное, но твоя Шапочка из фольги спасла твои штаны!"

        try: await message.bot.send_message(user_id, attacker_msg, parse_mode="HTML")
        except Exception: pass
        try: await message.bot.send_message(target_id, target_msg, parse_mode="HTML")
        except Exception: pass
        try: await message.delete()
        except Exception: pass
        return

    curse_until = now + 3600

    async with db_lock:
        await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                         (json.dumps(active_items), user_id, board_id))
        try:
            await db.execute("UPDATE Users SET cursed_until = ? WHERE user_id = ? AND board_id = ?",
                             (curse_until, target_id, board_id))
        except Exception as _cur_err:
            logger.warning(f"[cmd_curse] UPDATE Users.cursed_until failed ({board_id}): {_cur_err}")
        await db.commit()
    register_attacker_effect("laxative_gun", user_id, target_id, 3600)

    try: await message.bot.send_message(target_id, "🚽 Тебе подсыпали слабительное! В течение 1 часа ты не сможешь писать посты длиннее 50 символов (не успеешь дописать и побежишь в туалет).", parse_mode="HTML")
    except Exception: pass
    try: await message.bot.send_message(user_id, f"🚽 Ты успешно подсыпал слабительное Анону <b>[{get_anon_id(target_id)}]</b>!", parse_mode="HTML")
    except Exception: pass
    try: await message.delete()
    except Exception: pass

# Note: Active /schizopill handler is registered on main.dp with paranoid schizo AI rewrite & suit immunity
async def cmd_schizopill(message: types.Message, board_id: str | None = None):
    board_id = board_id or "b"
    user_id = message.from_user.id
    target_id = await get_reply_target(message)
    if not target_id:
        await message.reply("Сделай Reply на пост жертвы, чтобы скормить Шизо-Таблетку!")
        return
    if target_id == user_id:
        await message.reply("Ты пытаешься скормить таблетку самому себе.")
        return

    db = await get_pool()
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id)) as c:
        row = await c.fetchone()
        active_items_str = row[0] if row and row[0] else "{}"
    try: active_items = json.loads(active_items_str)
    except Exception: active_items = {}

    if not active_items.get("schizopill_gun"):
        await message.reply("У тебя нет Шизо-Таблетки! Купи её в /shop.")
        return

    from shared_state import count_active_attacker_effects, register_attacker_effect
    if count_active_attacker_effects("schizopill_gun", user_id) >= 2:
        await message.reply(
            "💊 <b>Лимит активных шизо-проклятий!</b>\n"
            "Ты уже накачал таблетками 2 анонов одновременно.\n"
            "Подожди окончания действия эффекта у жертв, прежде чем скармливать новую.\n"
            "Шизо-Таблетка осталась в твоем рюкзаке.",
            parse_mode="HTML"
        )
        return

    try:
        import main
        is_neut_fn = getattr(main, 'is_target_neutralized', None)
        if is_neut_fn:
            is_neut, reason = await is_neut_fn(target_id, board_id, db)
            if is_neut:
                await message.reply(
                    f"💊 <b>Защита от спама:</b> У этой цели УЖЕ активен дебафф ({reason})!\n"
                    f"На аноне может быть только 1 активный дебафф (кроме броска говна).\n"
                    f"Шизо-Таблетка осталась в твоем рюкзаке.",
                    parse_mode="HTML"
                )
                return
    except Exception:
        pass

    active_items["schizopill_gun"] = False
    now = int(time.time())

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (target_id, board_id)) as c:
        row = await c.fetchone()
        target_items_str = row[0] if row and row[0] else "{}"
    try: target_items = json.loads(target_items_str)
    except Exception: target_items = {}

    if target_items.get("tinfoil_hat", 0) > now:
        destroyed, left_h, left_m, _ = apply_tinfoil_damage(target_items, now, hours_damage=4.0, burn_chance=0.10)
        async with db_lock:
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(active_items), user_id, board_id))
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(target_items), target_id, board_id))
            await db.commit()

        if destroyed:
            attacker_msg = "👽 Психотропное вещество отражено Шапочкой из фольги жертвы! Но от перегрузки Шапочка жертвы <b>СГОРЕЛА ДОТЛА</b>!"
            target_msg = f"🔥 <b>ШАПОЧКА СГОРЕЛА!</b> Анон <b>[{get_anon_id(user_id)}]</b> пытался скормить тебе Шизо-Таблетку! Шапочка спасла твой разум, но <b>расплавилась</b>!"
        else:
            attacker_msg = f"👽 Психотропное вещество отражено Шапочкой из фольги жертвы! Фольга потеряла 4ч (осталось {left_h}ч {left_m}мин)."
            target_msg = f"👽 Анон <b>[{get_anon_id(user_id)}]</b> пытался скормить тебе Шизо-Таблетку! Шапочка спасла твой разум, но потеряла 4ч прочности (осталось {left_h}ч {left_m}мин)."

        try: await message.bot.send_message(user_id, attacker_msg, parse_mode="HTML")
        except Exception: pass
        try: await message.bot.send_message(target_id, target_msg, parse_mode="HTML")
        except Exception: pass
        try: await message.delete()
        except Exception: pass
        return

    target_items["schizo_pill_until"] = now + 3600

    async with db_lock:
        await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                         (json.dumps(active_items), user_id, board_id))
        await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                         (json.dumps(target_items), target_id, board_id))
        await db.commit()
    register_attacker_effect("schizopill_gun", user_id, target_id, 3600)

    try: await message.bot.send_message(target_id, "💊 Тебе подмешали Шизо-Таблетку! В течение 1 часа нейросеть будет переписывать все твои посты в бред шизофреника!", parse_mode="HTML")
    except Exception: pass
    try: await message.bot.send_message(user_id, f"💊 Ты успешно накормил Шизо-Таблеткой Анона <b>[{get_anon_id(target_id)}]</b>!", parse_mode="HTML")
    except Exception: pass
    try: await message.delete()
    except Exception: pass


# Note: Active /mega handler is registered on main.dp with persistent board pin settings
async def cmd_mega(message: types.Message, board_id: str | None = None, stream: str = 'ru', bot: Bot | None = None):
    if not board_id:
        board_id = "b"
    user_id = message.from_user.id if message.from_user else 0
    target_id = await get_reply_target(message)
    if not target_id:
        await message.reply("Сделай Reply на СВОЙ пост, который хочешь закрепить!")
        return
    if target_id != user_id:
        await message.reply("Мегафон работает только на свои собственные посты!")
        return

    db = await get_pool()
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id)) as c:
        row = await c.fetchone()
        active_items_str = row[0] if row and row[0] else "{}"
    try: active_items = json.loads(active_items_str)
    except Exception: active_items = {}

    if not active_items.get("megaphone_gun"):
        await message.reply("У тебя нет рупора! Купи его в /shop.")
        return

    active_items["megaphone_gun"] = False
    async with db_lock:
        await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                         (json.dumps(active_items), user_id, board_id))
        await db.commit()

    chat_id = message.chat.id
    target_msg_id = message.reply_to_message.message_id if message.reply_to_message else 0
    bot_inst = bot or getattr(message, "bot", None)

    try:
        if bot_inst:
            await bot_inst.pin_chat_message(chat_id, target_msg_id)
        try:
            if bot_inst:
                await bot_inst.send_message(user_id, "📣 Твой пост успешно закреплен с помощью Мегафона!", parse_mode="HTML")
        except Exception as _mg_err:
            logger.warning(f"[cmd_mega] Owner pin confirmation DM failed ({board_id}): {_mg_err}")
        try:
            if bot_inst:
                await bot_inst.send_message(chat_id, "📣 <b>ВНИМАНИЕ!</b> Кто-то из анонов проплатил закрепление поста через Мегафон!", reply_to_message_id=target_msg_id, parse_mode="HTML")
        except Exception as _mg_err:
            logger.warning(f"[cmd_mega] Chat megaphone announcement failed ({board_id}): {_mg_err}")
        try:
            await message.delete()
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Error pinning message in cmd_mega: {e}")
        active_items["megaphone_gun"] = True
        async with db_lock:
            await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                             (json.dumps(active_items), user_id, board_id))
            await db.commit()
        try:
            if bot_inst:
                await bot_inst.send_message(user_id, f"❌ Ошибка закрепления: {e}", parse_mode="HTML")
        except Exception as _mg_err:
            logger.warning(f"[cmd_mega] Pin failure DM failed ({board_id}): {_mg_err}")
        try:
            await message.delete()
        except Exception:
            pass


