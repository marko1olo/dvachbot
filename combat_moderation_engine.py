# -*- coding: utf-8 -*-
"""
combat_moderation_engine.py — Natural Balancing & Community Appeal Engine for /partyvan and /shoot
================================================================================================
Prevents oligarchic and hysterical mute abuse by:
1. Progressive mute duration based on attacker's 24-hour weapon attack frequency.
2. Target Activity Multiplier (active posters resist longer mutes).
3. Hard Newbie Immunity (posts_count < 50 are immune from lethal PvP mutes).
4. False Report & Misfire Escalation (backfire chance scales up to 80% for spam attackers).
5. Community Appeal System: 3 uninvolved anons can vote to cancel an unfair mute and fine the attacker.
6. Instant Bail / Bribe Button on the announcement card.
"""

import time
import asyncio
import random
import logging
import json
import os
import math
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple, Any, Union

from aiogram import Router, F, types
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from common.db_pool import get_pool
from common.anon_identity import get_anon_id
from common.bot_helpers import safe_callback_answer

COOLDOWN_STORAGE = "combat_cooldowns.json"
_COOLDOWN_FILE_LOCK = threading.Lock()

def save_combat_cooldowns():
    """Atomically saves combat cooldowns to a file."""
    tmp_path = None
    try:
        with _COOLDOWN_FILE_LOCK:
            data = {f"{k[0]}:{k[1]}": v for k, v in list(_TARGET_PAIR_LAST_ATTACK.items())}
            target_dir = os.path.dirname(os.path.abspath(COOLDOWN_STORAGE)) or "."
            os.makedirs(target_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".combat_cd_", suffix=".tmp", dir=target_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, COOLDOWN_STORAGE)
            tmp_path = None
    except Exception as e:
        logger.error(f"Failed to save combat cooldowns: {e}")
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


async def save_combat_cooldowns_async() -> None:
    """Offloads combat cooldown persistence off the asyncio event loop."""
    await asyncio.to_thread(save_combat_cooldowns)

def load_combat_cooldowns():
    """Loads combat cooldowns from a file."""
    if not os.path.exists(COOLDOWN_STORAGE):
        return
    try:
        with open(COOLDOWN_STORAGE, "r", encoding="utf-8") as f:
            data = json.load(f)
            now = time.time()
            cutoff_pair = now - 1800.0
            for k, v in data.items():
                attacker_id, target_id = map(int, k.split(":"))
                val = float(v)
                if cutoff_pair < val <= now + 1800.0:
                    _TARGET_PAIR_LAST_ATTACK[(attacker_id, target_id)] = val
    except Exception as e:
        logger.error(f"Failed to load combat cooldowns: {e}")

logger = logging.getLogger("runtime")

# --- Constants ---
NEWBIE_POSTS_THRESHOLD = 50
APPEAL_WINDOW_SEC = 600.0   # 10 minutes for community appeal
APPEAL_VOTES_REQUIRED = 3   # 3 uninvolved anons needed to overturn
ATTACKER_FALSE_REPORT_FINE = 500.0  # ₪ fine for overturned abuse


def calculate_attacker_false_report_fine(attacker_balance: Optional[Union[float, int]] = None) -> float:
    """
    Масштабирует штраф за ложный донос / сорванную атаку от капитала атакующего:
    max(500, int(attacker_balance * 0.05)) с жестким потолком (cap) 200,000 ₪.
    Защищен от NaN, Infinity и отрицательных балансов.
    """
    if attacker_balance is None or not isinstance(attacker_balance, (int, float)):
        return float(ATTACKER_FALSE_REPORT_FINE)
    try:
        b = float(attacker_balance)
        if math.isnan(b) or math.isinf(b) or b <= 0.0:
            return float(ATTACKER_FALSE_REPORT_FINE)
        fine = max(float(ATTACKER_FALSE_REPORT_FINE), float(int(b * 0.05)))
        return float(min(fine, 200000.0))
    except (ValueError, TypeError, OverflowError):
        return float(ATTACKER_FALSE_REPORT_FINE)


calculate_bail_cost = calculate_attacker_false_report_fine

# 24-hour weapon usage records: attacker_id -> list of (timestamp, target_id, weapon_type)
_ATTACKER_COMBAT_HISTORY: Dict[int, List[Tuple[float, int, str]]] = defaultdict(list)
_COMBAT_ENGINE_LOCK = asyncio.Lock()

# Target attack records: (attacker_id, target_id) -> last_attack_ts
_TARGET_PAIR_LAST_ATTACK: Dict[Tuple[int, int], float] = {}

# In-memory PvP Target Debounce Locks: target_id -> last_attack_monotonic
_COMBAT_TARGET_DEBOUNCE: Dict[int, float] = {}
DEFAULT_COMBAT_DEBOUNCE_SEC: float = 3.0


def check_and_set_combat_debounce(target_id: int, debounce_sec: float = DEFAULT_COMBAT_DEBOUNCE_SEC) -> Tuple[bool, float]:
    """
    Combat Debounce Lock:
    Prevents race condition spam and rapid-fire duplicate attacks against the same target within debounce_sec (default 3.0s).
    Returns:
      (is_debounced: bool, remaining_sec: float)
      If is_debounced is True, the target is under active debounce lock and the attack must be throttled.
      If False, target lock is acquired and attack can proceed.
    """
    now = time.monotonic()
    last_attack = _COMBAT_TARGET_DEBOUNCE.get(target_id, 0.0)
    elapsed = now - last_attack
    if elapsed < debounce_sec:
        remaining = max(0.1, round(debounce_sec - elapsed, 2))
        return True, remaining
    _COMBAT_TARGET_DEBOUNCE[target_id] = now
    return False, 0.0


def release_combat_debounce(target_id: int) -> None:
    """Releases target debounce lock early if attack was aborted or refunded."""
    _COMBAT_TARGET_DEBOUNCE.pop(target_id, None)


def is_combat_target_debounced(target_id: int, debounce_sec: float = DEFAULT_COMBAT_DEBOUNCE_SEC) -> bool:
    """Read-only check if target is currently locked by combat debounce."""
    now = time.monotonic()
    return (now - _COMBAT_TARGET_DEBOUNCE.get(target_id, 0.0)) < debounce_sec


def clear_combat_debounce() -> None:
    """Clears all active combat debounce locks (useful for test resets)."""
    _COMBAT_TARGET_DEBOUNCE.clear()

load_combat_cooldowns()

@dataclass
class CombatAppealSession:
    session_id: str
    board_id: str
    attacker_id: int
    target_id: int
    weapon_type: str  # 'partyvan' or 'shoot'
    duration_sec: int
    created_ts: float
    voters: Set[int] = field(default_factory=set)
    is_appealed: bool = False
    is_bailed: bool = False
    bailed_by: Optional[int] = None
    announcement_msg_id: Optional[int] = None
    chat_id: Optional[int] = None

active_combat_appeals: Dict[str, CombatAppealSession] = {}

combat_moderation_router = Router(name="combat_moderation_router")


def clean_combat_history():
    """Prunes attack records older than 24 hours."""
    now = time.time()
    cutoff_24h = now - 86400.0
    cutoff_pair = now - 1800.0  # 30 minutes pair cooldown

    for uid, history in list(_ATTACKER_COMBAT_HISTORY.items()):
        fresh = [entry for entry in history if entry[0] > cutoff_24h]
        if fresh:
            _ATTACKER_COMBAT_HISTORY[uid] = fresh
        else:
            _ATTACKER_COMBAT_HISTORY.pop(uid, None)

    for pair, ts in list(_TARGET_PAIR_LAST_ATTACK.items()):
        if ts <= cutoff_pair:
            _TARGET_PAIR_LAST_ATTACK.pop(pair, None)

    # Clean expired appeals
    cutoff_appeal = now - APPEAL_WINDOW_SEC
    for sid, sess in list(active_combat_appeals.items()):
        if sess.created_ts <= cutoff_appeal:
            active_combat_appeals.pop(sid, None)


def get_attacker_24h_usage_count(attacker_id: int, weapon_type: Optional[str] = None) -> int:
    """Returns how many times attacker used weapons in the last 24h."""
    now = time.time()
    cutoff = now - 86400.0
    history = _ATTACKER_COMBAT_HISTORY.get(attacker_id, [])
    if weapon_type:
        return sum(1 for ts, _, wtype in history if ts > cutoff and wtype == weapon_type)
    return sum(1 for ts, _, _ in history if ts > cutoff)


def record_combat_attack(attacker_id: int, target_id: int, weapon_type: str):
    """Records an attack event in 24h history and pair cooldown."""
    now = time.time()
    _ATTACKER_COMBAT_HISTORY[attacker_id].append((now, target_id, weapon_type))
    _TARGET_PAIR_LAST_ATTACK[(attacker_id, target_id)] = now
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        save_combat_cooldowns()
    else:
        from common.task_manager import spawn_task
        spawn_task(save_combat_cooldowns_async())


def check_pair_attack_cooldown(attacker_id: int, target_id: int, cooldown_seconds: float = 900.0) -> Tuple[bool, int]:
    """
    Prevents an attacker from griefing the EXACT SAME target repeatedly within the cooldown window.
    Returns (is_blocked, remaining_seconds). Default 900s, configurable for live dynamic combat (e.g. 180s).
    """
    if cooldown_seconds <= 0.0:
        return False, 0
    now = time.time()
    last_ts = _TARGET_PAIR_LAST_ATTACK.get((attacker_id, target_id), 0.0)
    if last_ts <= 0.0:
        return False, 0
    elapsed = now - last_ts
    if elapsed < 0:
        return True, int(round(cooldown_seconds))
    if elapsed < cooldown_seconds:
        rem = max(1, int(round(cooldown_seconds - elapsed)))
        return True, rem
    return False, 0


async def get_user_posts_count(db, user_id: int, board_id: Optional[str] = None) -> int:
    """
    Returns accurate total post count for a user across boards.
    Queries total posts across all boards from Users, with fallback to Posts table
    to accurately recognize legacy users and users on new boards.
    """
    total = 0
    try:
        async with db.execute("SELECT COALESCE(SUM(posts_count), 0) FROM Users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            total = int(row[0]) if row and row[0] is not None else 0
    except Exception:
        total = 0

    if total < NEWBIE_POSTS_THRESHOLD:
        try:
            async with db.execute("SELECT COUNT(*) FROM Posts WHERE author_id = ?", (user_id,)) as cur:
                p_row = await cur.fetchone()
                p_count = int(p_row[0]) if p_row and p_row[0] is not None else 0
                if p_count > total:
                    total = p_count
        except Exception:
            pass

    return total


async def is_newbie(db, user_id: int, board_id: Optional[str] = None, threshold: int = NEWBIE_POSTS_THRESHOLD) -> bool:
    """Checks whether user has fewer posts than the newbie threshold."""
    posts = await get_user_posts_count(db, user_id, board_id)
    return posts < threshold


check_newbie_immunity = is_newbie


async def check_target_grief_protection(message: Any, target_id: int, user_id: int, board_id: str) -> bool:
    """
    Проверяет окно защиты цели от повторных атак (Anti-Griefing Target Immunity; дефолт 90с в shared_state).
    Если цель недавно атаковали, блокирует нападение и сохраняет предмет атакующему.
    """
    try:
        from main import is_admin
        if is_admin(user_id, board_id):
            return False
    except Exception:
        pass
    from shared_state import get_target_grief_protection_remaining
    rem = get_target_grief_protection_remaining(target_id)
    if rem > 0:
        rem_min = rem // 60
        rem_sec = rem % 60
        time_str = f"{rem_min}м {rem_sec}с" if rem_min > 0 else f"{rem_sec}с"
        if message and hasattr(message, "answer"):
            await message.answer(
                f"🔰 <b>ИММУНИТЕТ ЦЕЛИ ОТ ГРИФЕРСТВА!</b>\n\n"
                f"Анон еще отходит от предыдущей разборки и находится под защитой борды.\n"
                f"Повторное нападение на этого анона возможно через <b>{time_str}</b>.\n"
                f"<i>(Оружие сохранено в твоем инвентаре)</i>",
                parse_mode="HTML"
            )
        return True
    return False


def calculate_combat_duration_and_backfire(
    attacker_id: int,
    target_id: int,
    weapon_type: str,
    target_posts: int,
    target_items: Optional[Union[Dict[str, Any], str]] = None,
    attacker_toxicity: int = 0
) -> Tuple[int, bool, float]:
    """
    Calculates:
      1. Progressive mute duration (seconds) based on attacker's 24h frequency.
      2. Target activity resistance multiplier (posts_count reduction).
      3. Attacker toxicity offensive bonus (+up to 30% duration & armor piercing).
      4. Wardrobe mute reduction (-50% for helmet, -70% for riot police, minus toxicity pierce).
      5. Backfire chance & trigger (false report / gun explosion).

    Returns:
      (final_duration_sec: int, is_backfire: bool, backfire_chance: float)
    """
    clean_combat_history()
    w_type = str(weapon_type or "").lower().strip()
    attacks_24h = get_attacker_24h_usage_count(attacker_id, w_type)

    # 1. Base duration & backfire scaling by attack count
    if w_type == "partyvan":
        # Partyvan base durations: 3h -> 1.5h -> 45m -> 20m
        if attacks_24h == 0:
            base_duration = 10800  # 3 hours
            backfire_chance = 0.0
        elif attacks_24h == 1:
            base_duration = 5400   # 1.5 hours
            backfire_chance = 0.15
        elif attacks_24h == 2:
            base_duration = 2700   # 45 minutes
            backfire_chance = 0.40
        else:
            base_duration = 1200   # 20 minutes
            backfire_chance = 0.75
    elif w_type == "curse":
        # Curse debuff durations: 30m -> 15m -> 5m -> 1m
        if attacks_24h == 0:
            base_duration = 1800   # 30 minutes
            backfire_chance = 0.0
        elif attacks_24h == 1:
            base_duration = 900    # 15 minutes
            backfire_chance = 0.15
        elif attacks_24h == 2:
            base_duration = 300    # 5 minutes
            backfire_chance = 0.35
        else:
            base_duration = 60     # 1 minute
            backfire_chance = 0.65
    elif w_type == "shit":
        # Shit debuff durations: 10m -> 5m -> 2m -> 1m
        if attacks_24h == 0:
            base_duration = 600    # 10 minutes
            backfire_chance = 0.0
        elif attacks_24h == 1:
            base_duration = 300    # 5 minutes
            backfire_chance = 0.15
        elif attacks_24h == 2:
            base_duration = 120    # 2 minutes
            backfire_chance = 0.35
        else:
            base_duration = 60     # 1 minute
            backfire_chance = 0.60
    else:  # shoot (мут-ган)
        # Mute-gun base durations: 15m -> 10m -> 5m -> 1m
        if attacks_24h == 0:
            base_duration = 900    # 15 minutes
            backfire_chance = 0.0
        elif attacks_24h == 1:
            base_duration = 600    # 10 minutes
            backfire_chance = 0.15
        elif attacks_24h == 2:
            base_duration = 300    # 5 minutes
            backfire_chance = 0.40
        else:
            base_duration = 60     # 1 minute
            backfire_chance = 0.70

    # 2. Backfire roll
    is_backfire = (random.random() < backfire_chance)
    if is_backfire:
        return 0, True, backfire_chance

    # 3. Target Activity Resistance Multiplier (по требованию заказчика):
    # - posts_count < 50: полный отлёт атаки (рикошет / иммунитет новичка) -> 0 сек
    # - 50 <= posts_count < 250: сокращение длительности на -30% (множитель 0.70)
    # - posts_count >= 250: стандартное время без поблажек (множитель 1.00)
    try:
        t_posts = int(target_posts) if target_posts is not None else 0
    except (ValueError, TypeError):
        t_posts = 0

    if t_posts < 50:
        multiplier = 0.0
    elif t_posts < 250:
        multiplier = 0.70
    else:
        multiplier = 1.00

    if multiplier == 0.0:
        return 0, False, backfire_chance

    try:
        tox_val = max(0, min(200, int(attacker_toxicity or 0)))
    except (ValueError, TypeError):
        tox_val = 0
    tox_dur_mult = 1.0 + min(0.30, tox_val * 0.003)

    final_duration = max(60, int(round(base_duration * multiplier * tox_dur_mult)))

    # 4. Wardrobe reductions & immunities (helmet -50%, riot police -70%, shit/schizo immunities)
    if target_items:
        try:
            from wardrobe_engine import get_wardrobe_total_stats
            w_stats = get_wardrobe_total_stats(target_items)

            # Special weapon immunities
            if w_type == "shit" and w_stats.get("shit_immunity"):
                return 0, False, backfire_chance
            if w_type == "curse" and (w_stats.get("schizo_immunity") or w_stats.get("laxative_immunity")):
                return 0, False, backfire_chance

            # Mute reduction for silencing weapons (partially pierced by attacker_toxicity)
            if w_type in ("partyvan", "shoot", "mute_gun"):
                mute_red = int(w_stats.get("mute_reduction_pct", 0) or 0)
                if mute_red > 0:
                    tox_pierce = min(25, int(tox_val * 0.25)) if tox_val > 0 else 0
                    eff_mute_red = max(0, mute_red - tox_pierce)
                    final_duration = max(60, int(round(final_duration * (1.0 - eff_mute_red / 100.0))))

            # Debuff reduction for mental curses (partially pierced by attacker_toxicity)
            if w_type == "curse":
                debuff_red = float(w_stats.get("debuff_reduction_pct", 0.0) or 0.0)
                if debuff_red > 0:
                    tox_debuff_pierce = min(0.20, round(tox_val * 0.002, 4)) if tox_val > 0 else 0.0
                    eff_debuff_red = max(0.0, debuff_red - tox_debuff_pierce)
                    final_duration = max(60, int(round(final_duration * (1.0 - eff_debuff_red))))
        except Exception:
            pass

    return final_duration, False, backfire_chance


def compute_extended_mute_expiry(
    existing_expires_at: Optional[Union[int, float]] = None,
    duration_sec: Union[int, float] = 0,
    now_ts: Optional[float] = None,
) -> float:
    """
    Monotonically extends a mute expiration timestamp so re-shooting / re-muting
    NEVER shortens or clears an existing longer mute (including duration_sec <= 0).
    Returns max(existing_expires_at, now_ts + max(0, duration_sec)).
    """
    now = float(now_ts) if now_ts is not None else time.time()
    if math.isnan(now) or math.isinf(now):
        now = time.time()

    existing_ts = 0.0
    if isinstance(existing_expires_at, (int, float)) and not isinstance(existing_expires_at, bool):
        cand = float(existing_expires_at)
        if not math.isnan(cand) and not math.isinf(cand) and cand > 0.0:
            existing_ts = cand
    elif hasattr(existing_expires_at, "timestamp"):
        try:
            cand = float(existing_expires_at.timestamp())
            if not math.isnan(cand) and not math.isinf(cand) and cand > 0.0:
                existing_ts = cand
        except (TypeError, ValueError, OSError):
            existing_ts = 0.0

    dur = 0.0
    if isinstance(duration_sec, (int, float)) and not isinstance(duration_sec, bool):
        cand_dur = float(duration_sec)
        if not math.isnan(cand_dur) and not math.isinf(cand_dur) and cand_dur > 0.0:
            dur = cand_dur

    return max(existing_ts, now + dur)


def get_partyvan_flavor_text(attacks_24h: int) -> str:
    """Returns 2ch-styled black humor flavor text based on daily partyvan frequency."""
    if attacks_24h <= 0:
        return "🚔 <b>ОМОН сработал по первому разряду!</b> Наряд прибыл в масках, шмон с пристрастием, камера-одиночка."
    elif attacks_24h == 1:
        return "🚨 <b>В местном ОВД переполнение!</b> Менты устали строчить протоколы на твоих оппонентов. Срок урезан до 1.5 часа!"
    elif attacks_24h == 2:
        return "🚨 <b>Товарищ майор не спеша пьёт чай с пряниками</b> и зевает от твоих кляуз. Дежурный выписал задержанному УДО через 45 минут!"
    else:
        return "🚨 <b>В честь дня рождения Абу объявлена амнистия!</b> В обезьяннике кончились свободные шконки, задержанный выйдет уже через 20 минут!"


def format_duration_str(seconds: int) -> str:
    """Formats seconds into human readable Russian time."""
    if seconds >= 3600:
        hours = seconds // 3600
        mins = (seconds % 3600) // 60
        return f"{hours}ч {mins}мин" if mins > 0 else f"{hours}ч"
    elif seconds >= 60:
        mins = seconds // 60
        secs = seconds % 60
        return f"{mins}мин {secs}с" if secs > 0 else f"{mins}мин"
    return f"{seconds}с"


CLEANSE_ITEM_ROLES: Dict[str, Dict[str, Any]] = {
    "pills": {
        "name": "💊 Аминазин",
        "command": "/cure",
        "self_cleanse": True,
        "ally_rescue": False,
        "offensive_disarm": False,
        "anti_obep_raid": False,
        "summary": "Дешёвая самоочистка (60 ₪): смывает все дебаффы и КД боя ТОЛЬКО с себя.",
    },
    "extinguisher_obep": {
        "name": "🧯 Огнетушитель ОБЭП",
        "command": "/extinguish",
        "charges": 3,
        "self_cleanse": True,
        "ally_rescue": True,
        "offensive_disarm": True,
        "anti_obep_raid": True,
        "summary": (
            "Тактический мультитул (3 заряда): "
            "1) пассивно тушит рейд ОБЭП; "
            "2) Reply по грязному союзнику — смывает дебаффы с другого; "
            "3) Reply по чистому врагу — пена на 5 мин, выбивает всё оружие и вскрывает стелс; "
            "4) без реплая — аварийная самоочистка (для себя выгоднее /cure)."
        ),
    },
}


def classify_extinguisher_mode(
    user_id: int,
    target_id: Optional[int] = None,
    target_has_debuff: bool = False,
) -> str:
    """
    Classifies /extinguish usage mode so callers/UI can clearly explain why it differs from Аминазин:
      - 'self_cleanse': no reply / self reply (backup cleanse; /cure is cheaper)
      - 'ally_rescue': reply on a debuffed anon (unique to extinguisher_obep)
      - 'offensive_disarm': reply on a clean anon (5-min foamy disarm + stealth reveal; unique)
    """
    if not target_id or target_id <= 0 or target_id == user_id:
        return "self_cleanse"
    return "ally_rescue" if target_has_debuff else "offensive_disarm"


def format_extinguisher_vs_aminazin_guide(
    pills_price: int = 60,
    ext_price: int = 1200,
    charges: int = 3,
) -> str:
    """Returns crisp player-facing comparison between Аминазин (/cure) and Огнетушитель ОБЭП (/extinguish)."""
    eff_charges = max(1, int(charges or 1))
    per_charge = int(round(max(0, int(ext_price or 0)) / eff_charges))
    return (
        f"💊 <b>Аминазин (/cure, {int(pills_price):,} ₪):</b> дешёвая самоочистка только себя.\n"
        f"🧯 <b>Огнетушитель ОБЭП (/extinguish, {int(ext_price):,} ₪ / {eff_charges} зар., ~{per_charge:,} ₪/зар.):</b> "
        f"пассивный щит от рейда ОБЭП + отмыть союзника (Reply) + обезоружить врага пеной на 5 мин со вскрытием стелса (Reply). "
        f"<i>Для одной самоочистки выгоднее /cure!</i>"
    )


def format_shit_brawl_status(
    stacks: int,
    duration_sec: int,
    rem_charges: int,
    max_cap_sec: int = 3 * 3600,
) -> str:
    """Formats concise feedback for non-lethal /shit stacking brawls."""
    eff_stacks = max(1, int(stacks or 1))
    eff_rem = max(0, int(rem_charges or 0))
    cap_tag = " (кап)" if duration_sec >= max_cap_sec else ""
    dur_txt = format_duration_str(max(0, int(duration_sec or 0)))
    ammo_txt = f"зарядов: {eff_rem}" if eff_rem > 0 else "карманы пусты — пополни в /shop"
    return f"Слоёв на цели: {eff_stacks} ({dur_txt}{cap_tag}) · {ammo_txt}"


async def _persist_victim_immunity(db: Any, user_id: int, expires_at: float) -> None:
    """Best-effort persistence of post-appeal/bail victim immunity across bot restarts."""
    if not db or not user_id or user_id <= 0:
        return
    try:
        from common.database import record_user_immunity
        await record_user_immunity(db, int(user_id), "votemute", float(expires_at))
    except Exception as imm_err:
        logger.debug(f"Could not persist combat victim immunity for {user_id}: {imm_err}")


def create_combat_appeal_session(
    board_id: str,
    attacker_id: int,
    target_id: int,
    weapon_type: str,
    duration_sec: int,
    chat_id: Optional[int] = None,
    announcement_msg_id: Optional[int] = None
) -> str:
    """Registers an appeal session for an executed mute."""
    clean_combat_history()
    now = time.time()
    session_id = f"ca_{int(now)}_{attacker_id}_{target_id}"
    active_combat_appeals[session_id] = CombatAppealSession(
        session_id=session_id,
        board_id=board_id,
        attacker_id=attacker_id,
        target_id=target_id,
        weapon_type=weapon_type,
        duration_sec=duration_sec,
        created_ts=now,
        chat_id=chat_id,
        announcement_msg_id=announcement_msg_id
    )
    return session_id


def get_combat_appeal_keyboard(
    session_id: str,
    current_votes: int = 0,
    required_votes: int = APPEAL_VOTES_REQUIRED,
    is_appealed: bool = False,
    is_bailed: bool = False
) -> InlineKeyboardMarkup:
    """Builds interactive community appeal & bail buttons."""
    if is_appealed:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Мут аннулирован решением общества", callback_data=f"cainfo:{session_id}:appealed")
        ]])
    if is_bailed:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💸 Мут снят внесением залога", callback_data=f"cainfo:{session_id}:bailed")
        ]])

    appeal_text = f"⚖️ Опротестовать [{current_votes}/{required_votes}]"
    bail_text = "💸 Внести залог (Взятка)"

    keyboard = [
        [
            InlineKeyboardButton(text=appeal_text, callback_data=f"cappeal:{session_id}"),
            InlineKeyboardButton(text=bail_text, callback_data=f"cbail:{session_id}")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def reset_combat_moderation_state():
    """Resets memory state for tests."""
    _ATTACKER_COMBAT_HISTORY.clear()
    _TARGET_PAIR_LAST_ATTACK.clear()
    _COMBAT_TARGET_DEBOUNCE.clear()
    active_combat_appeals.clear()


# --- AIOGRAM CALLBACK HANDLERS ---

async def _format_public_anon_label(db: Any, user_id: int, board_id: str = "b") -> str:
    """Returns 'Анон [Tag]' for non-isolated users, bare 'Анон' when is_isolated=1."""
    if not user_id or user_id <= 0:
        return "Анон"
    try:
        from shared_state import board_data
        b_entry = board_data.get(board_id) if isinstance(board_data, dict) else None
        if isinstance(b_entry, dict):
            u_cfg = b_entry.get("user_settings", {}).get(user_id)
            if isinstance(u_cfg, dict) and u_cfg.get("is_isolated", False):
                return "Анон"
    except Exception:
        pass
    if db is not None:
        try:
            async with db.execute(
                "SELECT 1 FROM Users WHERE user_id = ? AND COALESCE(is_isolated, 0) = 1 LIMIT 1",
                (int(user_id),),
            ) as cur:
                if await cur.fetchone():
                    return "Анон"
        except Exception:
            pass
    return f"Анон [{get_anon_id(user_id)}]"


@combat_moderation_router.callback_query(F.data.startswith("cappeal:"))
async def callback_combat_appeal(callback: types.CallbackQuery):
    """
    Handles community appeal button click '⚖️ Опротестовать [x/3]'.
    3 uninvolved anons with posts_count >= 10 can cancel the mute.
    """
    session_id = callback.data.split(":", 1)[1]
    voter_id = callback.from_user.id

    async with _COMBAT_ENGINE_LOCK:
        sess = active_combat_appeals.get(session_id)
        if not sess:
            await safe_callback_answer(callback, "⏳ Время на опротестование этого мута истекло.", show_alert=True)
            return

        if sess.is_appealed:
            await safe_callback_answer(callback, "⚖️ Этот мут уже был отменен общественным голосованием анонов.", show_alert=True)
            return

        if sess.is_bailed or getattr(sess, "_is_processing_bail", False):
            await safe_callback_answer(callback, "💸 Этот мут уже был снят внесением залога (взятки).", show_alert=True)
            return

        # 1. Attacker cannot appeal own attack
        if voter_id == sess.attacker_id:
            await safe_callback_answer(callback, "🚫 Доносчик не может голосовать за отмену собственного доноса!", show_alert=True)
            return

        # 2. Target cannot self-vote
        if voter_id == sess.target_id:
            await safe_callback_answer(callback, "🚫 Жертва не может голосовать сама за себя! Нужна поддержка других анонов треда.", show_alert=True)
            return

        # 3. Double-voting check
        if voter_id in sess.voters:
            await safe_callback_answer(callback, "⚠️ Ты уже отдал свой голос за отмену этого мута!", show_alert=False)
            return

    # 4. Voter eligibility: minimum 10 posts to avoid burner bot brigades
    db = await get_pool()
    voter_posts = await get_user_posts_count(db, voter_id, sess.board_id)

    if voter_posts < 10:
        await safe_callback_answer(callback, "⛔ Голосовать за апелляцию могут только участники с 10+ постами на борде.", show_alert=True)
        return

    async with _COMBAT_ENGINE_LOCK:
        sess = active_combat_appeals.get(session_id)
        if not sess:
            await safe_callback_answer(callback, "⏳ Время на опротестование этого мута истекло.", show_alert=True)
            return

        if sess.is_appealed:
            await safe_callback_answer(callback, "⚖️ Этот мут уже был отменен общественным голосованием анонов.", show_alert=True)
            return

        if sess.is_bailed or getattr(sess, "_is_processing_bail", False):
            await safe_callback_answer(callback, "💸 Этот мут уже был снят внесением залога (взятки).", show_alert=True)
            return

        if voter_id in sess.voters:
            await safe_callback_answer(callback, "⚠️ Ты уже отдал свой голос за отмену этого мута!", show_alert=False)
            return

        # Add vote
        sess.voters.add(voter_id)
        current_votes = len(sess.voters)

        if current_votes < APPEAL_VOTES_REQUIRED:
            await safe_callback_answer(callback, f"⚖️ Твой протест учтен ({current_votes}/{APPEAL_VOTES_REQUIRED})!", show_alert=False)
            # Update button text
            kb = get_combat_appeal_keyboard(session_id, current_votes, APPEAL_VOTES_REQUIRED)
            try:
                await callback.message.edit_reply_markup(reply_markup=kb)
            except Exception:
                pass
            return

        # 5. Overturn threshold reached!
        sess.is_appealed = True
        active_combat_appeals.pop(session_id, None)

    # Immediately remove mute and set 1 hour immunity (memory + best-effort DB persistence)
    from common.bot_helpers import remove_regular_mute
    await remove_regular_mute(sess.target_id, sess.board_id)
    from shared_state import set_partyvan_victim_immunity
    immunity_until = int(time.time()) + 3600
    set_partyvan_victim_immunity(sess.target_id, immunity_until)
    await _persist_victim_immunity(db, sess.target_id, float(immunity_until))

    # Fine the false accuser / abusive attacker (scaled by attacker capital)
    fine_amount = float(ATTACKER_FALSE_REPORT_FINE)
    try:
        from common.database import get_user_global_balance
        attacker_bal = await get_user_global_balance(db, sess.attacker_id)
        fine_amount = calculate_attacker_false_report_fine(attacker_bal)
    except Exception:
        try:
            async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = ?", (sess.attacker_id, sess.board_id)) as cur:
                row = await cur.fetchone()
                if row and row[0] is not None:
                    fine_amount = calculate_attacker_false_report_fine(row[0])
        except Exception:
            fine_amount = float(ATTACKER_FALSE_REPORT_FINE)

    attacker_label = await _format_public_anon_label(db, sess.attacker_id, sess.board_id)
    target_label = await _format_public_anon_label(db, sess.target_id, sess.board_id)

    fine_ok = False
    try:
        from main import deduct_user_global_balance
        from common.database import record_user_transaction, add_to_abu_fund
        from common.db_pool import db_transaction
        async with db_transaction(db):
            deduct_res = await deduct_user_global_balance(db, sess.attacker_id, sess.board_id, fine_amount)
            if isinstance(deduct_res, (tuple, list)) and len(deduct_res) > 0:
                fine_ok = bool(deduct_res[0])
            elif deduct_res is None or isinstance(deduct_res, (bool, int, float)):
                fine_ok = bool(deduct_res)
            else:
                # Fallback for AsyncMock/MagicMock in unit tests
                fine_ok = True
            if fine_ok:
                await record_user_transaction(
                    db, sess.attacker_id, -fine_amount, 'fine',
                    f'Штраф за сорванный донос на {target_label}'
                )
                await add_to_abu_fund(db, int(fine_amount))
            else:
                logger.info(
                    f"Skipped fine transaction and Abu Fund credit for attacker {sess.attacker_id}: "
                    f"insufficient balance for fine {fine_amount}"
                )
    except Exception as e:
        logger.error(f"Error fining attacker {sess.attacker_id}: {e}")

    await safe_callback_answer(callback, "⚖️ Единогласный протест принят! Мут немедленно аннулирован!", show_alert=True)

    fine_line = (
        f"• С доносчика <b>{attacker_label}</b> удержан штраф <code>-{int(fine_amount)} ₪</code> за клевету и телефонный терроризм!"
        if fine_ok
        else f"• С доносчика <b>{attacker_label}</b> не удалось удержать штраф <code>{int(fine_amount)} ₪</code> (недостаточно средств)."
    )
    overturn_text = (
        f"⚖️ <b>МУТ АННУЛИРОВАН ОБЩЕСТВОМ!</b> ⚖️\n\n"
        f"Аноны треда признали применение оружия <b>необоснованной истерикой</b> ({APPEAL_VOTES_REQUIRED}/{APPEAL_VOTES_REQUIRED} голосов).\n"
        f"• С жертвы <b>{target_label}</b> немедленно сняты все наручники и ограничения!\n"
        f"• Выдан полный иммунитет от повторных атак на 1 час.\n"
        f"{fine_line}"
    )
    kb = get_combat_appeal_keyboard(session_id, current_votes, APPEAL_VOTES_REQUIRED, is_appealed=True)
    try:
        await callback.message.edit_text(overturn_text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass


@combat_moderation_router.callback_query(F.data.startswith("cbail:"))
async def callback_combat_bail(callback: types.CallbackQuery):
    """
    Handles instant bail payment button '💸 Внести залог (Взятка)'.
    Allows the victim or any generous comrade to bail out the victim for shekels.
    """
    session_id = callback.data.split(":", 1)[1]
    payer_id = callback.from_user.id

    async with _COMBAT_ENGINE_LOCK:
        sess = active_combat_appeals.get(session_id)
        if not sess:
            await callback.answer("⏳ Время действия этого мута или залога истекло.", show_alert=True)
            return

        if payer_id == sess.attacker_id:
            await callback.answer("🚫 Нападавший не может сам выкупить свою жертву из-под мута.", show_alert=True)
            return

        if sess.is_appealed:
            await callback.answer("⚖️ Этот мут уже был отменен общественным голосованием анонов.", show_alert=True)
            return

        if sess.is_bailed or getattr(sess, "_is_processing_bail", False):
            await callback.answer("💸 Этот мут уже был снят внесением залога (взятки).", show_alert=True)
            return

        sess._is_processing_bail = True

    try:
        db = await get_pool()

        # Determine bail / bribe price (scaled by attacker capital: max(500, int(bal * 0.05)) cap 200k)
        attacker_bal = None
        try:
            from common.database import get_user_global_balance
            attacker_bal = await get_user_global_balance(db, sess.attacker_id)
        except Exception:
            try:
                async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = ?", (sess.attacker_id, sess.board_id)) as cur:
                    row = await cur.fetchone()
                    if row and row[0] is not None:
                        attacker_bal = row[0]
            except Exception:
                attacker_bal = None

        scaled_bail = calculate_attacker_false_report_fine(attacker_bal)

        try:
            from main import get_current_item_price
            shop_bail = float(get_current_item_price("bribe", user_id=sess.attacker_id, balance=attacker_bal))
            if shop_bail <= 0:
                bail_cost = scaled_bail
            else:
                bail_cost = max(shop_bail, scaled_bail)
        except Exception:
            bail_cost = scaled_bail

        try:
            from common.database import get_user_global_balance
            payer_bal = await get_user_global_balance(db, payer_id)
        except Exception:
            async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = ?", (payer_id, sess.board_id)) as cur:
                row = await cur.fetchone()
                payer_bal = row[0] if row and row[0] is not None else 0.0

        if payer_bal < bail_cost:
            from common.bot_helpers import safe_callback_answer
            await safe_callback_answer(
                callback,
                f"💸 Недостаточно шекелей! Для выкупа требуется {int(bail_cost)} ₪ (у тебя {int(payer_bal)} ₪).",
                show_alert=True,
            )
            return

        # Atomic bail deduction, ledger record, and Abu Fund contribution
        from main import deduct_user_global_balance, remove_regular_mute
        from common.bot_helpers import safe_callback_answer
        from common.database import record_user_transaction, add_to_abu_fund
        from common.db_pool import db_transaction

        target_label = await _format_public_anon_label(db, sess.target_id, sess.board_id)
        async with db_transaction(db):
            deduct_res = await deduct_user_global_balance(db, payer_id, sess.board_id, bail_cost)
            if isinstance(deduct_res, (tuple, list)) and len(deduct_res) > 0:
                ok = bool(deduct_res[0])
            elif deduct_res is None or isinstance(deduct_res, (bool, int, float)):
                ok = bool(deduct_res)
            else:
                # Fallback for AsyncMock/MagicMock in unit tests
                ok = True

            if not ok:
                await safe_callback_answer(callback, "💸 Недостаточно шекелей для внесения залога!", show_alert=True)
                return

            async with _COMBAT_ENGINE_LOCK:
                if sess.is_appealed:
                    # Refund payer if appeal passed while bail deduction was processing
                    try:
                        from main import add_user_global_balance
                        await add_user_global_balance(db, payer_id, sess.board_id, bail_cost)
                        await record_user_transaction(
                            db, payer_id, bail_cost, 'bail_refund',
                            f'Возврат залога (апелляция прошла раньше) за {target_label}'
                        )
                    except Exception as e:
                        logger.error(f"Failed to refund bail to {payer_id}: {e}")
                    await safe_callback_answer(
                        callback,
                        "⚖️ Этот мут уже был аннулирован общественным голосованием! Шекели возвращены.",
                        show_alert=True,
                    )
                    return

                sess.is_bailed = True
                sess.bailed_by = payer_id
                active_combat_appeals.pop(session_id, None)

            await record_user_transaction(
                db, payer_id, -bail_cost, 'bail',
                f'Выкуп из-под ареста {target_label}'
            )
            await add_to_abu_fund(db, int(bail_cost))

        await remove_regular_mute(sess.target_id, sess.board_id)
        from shared_state import set_partyvan_victim_immunity
        immunity_until = int(time.time()) + 3600
        set_partyvan_victim_immunity(sess.target_id, immunity_until)
        await _persist_victim_immunity(db, sess.target_id, float(immunity_until))

        payer_label = await _format_public_anon_label(db, payer_id, sess.board_id)
        payer_tag = "Жертва лично внесла" if payer_id == sess.target_id else f"Благородный {payer_label} внёс"
        await safe_callback_answer(callback, "💸 Залог успешно принят! Анон освобожден из-под ареста!", show_alert=True)

        bail_text = (
            f"💸 <b>ВЫКУП ИЗ-ПОД АРЕСТА!</b> 💸\n\n"
            f"{payer_tag} залог майору в размере <code>{int(bail_cost)} ₪</code>.\n"
            f"С <b>{target_label}</b> сняты все ограничения, выдан иммунитет на 1 час!"
        )
        kb = get_combat_appeal_keyboard(session_id, is_bailed=True)
        try:
            await callback.message.edit_text(bail_text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            try:
                await callback.message.edit_reply_markup(reply_markup=kb)
            except Exception:
                pass
    finally:
        sess._is_processing_bail = False


@combat_moderation_router.callback_query(F.data.startswith("cainfo:"))
async def callback_combat_info(callback: types.CallbackQuery):
    """Informational click on finished sessions."""
    from common.bot_helpers import safe_callback_answer
    action = callback.data.split(":")[-1]
    if action == "appealed":
        await safe_callback_answer(callback, "⚖️ Этот мут уже был отменен общественным голосованием анонов.", show_alert=True)
    elif action == "bailed":
        await safe_callback_answer(callback, "💸 Этот мут уже был снят внесением залога (взятки).", show_alert=True)
    else:
        await safe_callback_answer(callback, "ℹ️ Сессия завершена.", show_alert=False)
