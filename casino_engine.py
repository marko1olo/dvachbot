# -*- coding: utf-8 -*-
"""
casino_engine.py — High-Performance Underground Casino Engine for ТГАЧ
Supports Slots 777, 50/50 Coinflip, Classic Blackjack (21), and Russian Roulette.
Features interactive lobbies, non-triggering previews, bet adjusters, and atomic balance integration.
"""

import random
import time
import asyncio
import logging
import math
from contextlib import asynccontextmanager
from typing import List, Tuple, Dict, Optional, Any
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from common.season_config import is_tax_holiday_active

logger = logging.getLogger(__name__)

# Global lock for thread-safe active sessions
session_lock = asyncio.Lock()
active_bj_sessions: Dict[int, Dict[str, Any]] = {}
active_roulette_sessions: Dict[int, Dict[str, Any]] = {}


def format_shekels(amount: int | float, show_sign: bool = False) -> str:
    """
    Красивое форматирование баланса и выигрышей с разделителями тысяч (пробел)
    и защитой от float-артефактов (например, '1 500 ₪' вместо '1500.0000000001 ₪').
    """
    if amount is None or (isinstance(amount, float) and (math.isnan(amount) or math.isinf(amount))):
        return "0 ₪"
    try:
        rounded = round(float(amount), 2)
        if abs(rounded - round(rounded)) < 1e-5:
            val_int = int(round(rounded))
            sign_prefix = "+" if (show_sign and val_int > 0) else ""
            formatted = f"{val_int:,}".replace(",", " ")
            return f"{sign_prefix}{formatted} ₪"
        else:
            sign_prefix = "+" if (show_sign and rounded > 0) else ""
            formatted = f"{rounded:,.2f}".replace(",", " ")
            return f"{sign_prefix}{formatted} ₪"
    except (ValueError, TypeError, OverflowError):
        return "0 ₪"

# -----------------------------------------------------------------------------
# Configuration & Payout Tables
# -----------------------------------------------------------------------------

MIN_CASINO_BET = 10
MAX_CASINO_BET = 1_000_000
MAX_ROULETTE_BET = 1_000_000

# Dynamic Bet Tiers based on player balance:
# - Новички (баланс <= 10,000 ₪): max bet = 1,000 ₪ (защита от мгновенного слива новичков)
# - Средний класс (10,000 < баланс <= 100,000 ₪): max bet = 25,000 ₪
# - Зажиточные (100,000 < баланс <= 500,000 ₪): max bet = 150,000 ₪
# - Олигархи (500,000 < баланс <= 2,000,000 ₪): макс ставка = 500,000 ₪
# - Киты / Мультимиллионеры (баланс > 2,000,000 ₪): макс ставка = 1,000,000 ₪ (абсолютный потолок)
BET_TIERS = [
    (10_000, 1_000, "Новички"),
    (100_000, 25_000, "Средний класс"),
    (500_000, 150_000, "Зажиточные"),
    (2_000_000, 500_000, "Олигархи"),
    (float("inf"), 1_000_000, "Киты / Мультимиллионеры"),
]


def get_max_bet_for_balance(balance: int | float) -> int:
    """
    Dynamic Bet Caps:
    - Новички (баланс <= 10,000 ₪): максимальная ставка = 1,000 ₪.
    - Средний класс (10,000 < баланс <= 100,000 ₪): максимальная ставка = 25,000 ₪.
    - Зажиточные (100,000 < баланс <= 500,000 ₪): максимальная ставка = 150,000 ₪.
    - Олигархи (500,000 < баланс <= 2,000,000 ₪): максимальная ставка = 500,000 ₪.
    - Киты / Мультимиллионеры (баланс > 2,000,000 ₪): абсолютный потолок максимальной ставки = 1,000,000 ₪.
    """
    try:
        if balance is None or not isinstance(balance, (int, float)) or math.isnan(balance) or math.isinf(balance):
            bal = 0
        else:
            bal = max(0, int(balance))
    except (ValueError, TypeError, OverflowError):
        bal = 0

    if bal <= 10_000:
        return 1_000
    elif bal <= 100_000:
        return 25_000
    elif bal <= 500_000:
        return 150_000
    elif bal <= 2_000_000:
        return 500_000
    else:
        return 1_000_000


def get_dynamic_max_bet(balance: int | float) -> int:
    """Alias for get_max_bet_for_balance."""
    return get_max_bet_for_balance(balance)


def validate_casino_bet(bet: Any, balance: int | float) -> Tuple[bool, int, str]:
    """
    Validates a bet against MIN_CASINO_BET and dynamic cap based on balance.
    Enforces positive integer bets (rejects floats, fractions, negative values, NaN/Inf).
    Returns: (is_valid, max_allowed, error_msg)
    """
    try:
        if balance is None or not isinstance(balance, (int, float)) or math.isnan(balance) or math.isinf(balance):
            bal = 0
        else:
            bal = max(0, int(balance))
    except (ValueError, TypeError, OverflowError):
        bal = 0

    max_allowed = min(MAX_CASINO_BET, get_max_bet_for_balance(bal))

    if bet is None or not isinstance(bet, (int, float)) or math.isnan(bet) or math.isinf(bet):
        return False, max_allowed, "Некорректная ставка."

    try:
        bet_int = int(bet)
    except (ValueError, TypeError, OverflowError):
        return False, max_allowed, "Некорректная ставка."

    # Float fraction check (e.g. 10.5) to prevent float precision exploit
    if bet != bet_int:
        return False, max_allowed, "Ставка должна быть целым числом шекелей."

    if bet_int < MIN_CASINO_BET:
        return False, max_allowed, f"Минимальная ставка: {MIN_CASINO_BET} ₪"
    if bet_int > max_allowed:
        return False, max_allowed, f"Максимальная ставка для вашего баланса ({bal:,} ₪): {max_allowed:,} ₪"
    if bet_int > bal:
        return False, max_allowed, f"Недостаточно средств. Ваш баланс: {bal:,} ₪"
    return True, max_allowed, ""


def clamp_bet_to_limits(bet: Any, balance: int | float) -> int:
    """
    Clamps bet between MIN_CASINO_BET and dynamic maximum allowed bet.
    Safely sanitizes NaN, Inf, negative values and floats.
    """
    try:
        if balance is None or not isinstance(balance, (int, float)) or math.isnan(balance) or math.isinf(balance):
            bal = 0
        else:
            bal = max(0, int(balance))
    except (ValueError, TypeError, OverflowError):
        bal = 0

    max_allowed = min(MAX_CASINO_BET, get_max_bet_for_balance(bal))
    if max_allowed < MIN_CASINO_BET:
        return MIN_CASINO_BET

    try:
        if bet is None or not isinstance(bet, (int, float)) or math.isnan(bet):
            bet_int = MIN_CASINO_BET
        elif math.isinf(bet):
            bet_int = max_allowed if bet > 0 else MIN_CASINO_BET
        else:
            bet_int = int(bet)
    except (ValueError, TypeError, OverflowError):
        bet_int = MIN_CASINO_BET

    return max(MIN_CASINO_BET, min(max_allowed, bet_int))


# Jackpot & High-Win Tax
def calculate_jackpot_tax(net_profit: int | float, multiplier: float = 1.0) -> Tuple[int, int, str]:
    """
    Налог на джекпоты и крупные выигрыши (Jackpot & High-Win Tax):
    - При чистом выигрыше >= 10,000 ₪ или коэффициенте >= 4.0x:
      * Взимается 10% налог на выигрыш (перечисляется в Фонд Яхты Абу).
      * Игрок получает 90% чистой прибыли.
      * В сообщении указывается: "🏛️ Налог Абу (10%): -X ₪ перечислено в фонд яхты".
    Returns: (tax_amount, player_profit_after_tax, tax_message)
    """
    if (
        net_profit is None
        or not isinstance(net_profit, (int, float))
        or math.isnan(net_profit)
        or math.isinf(net_profit)
    ):
        return 0, 0, ""

    try:
        net = int(net_profit)
    except (ValueError, TypeError, OverflowError):
        return 0, 0, ""

    if net <= 0:
        return 0, 0, ""

    mult = float(multiplier) if isinstance(multiplier, (int, float)) and not math.isnan(multiplier) else 1.0

    if is_tax_holiday_active():
        if net >= 10_000 or mult >= 4.0:
            return 0, net, "🎄 Налоговые каникулы: 0% налог на выигрыш!"
        return 0, net, ""

    if net >= 10_000 or mult >= 4.0:
        tax = int(round(net * 0.10))
        payout = net - tax
        message = f"🏛️ Налог Абу (10%): -{tax} ₪ перечислено в фонд яхты"
        return tax, payout, message

    return 0, net, ""


def calculate_win_tax(net_profit: int | float, multiplier: float = 1.0) -> Tuple[int, int]:
    """
    Returns: (tax_amount, payout_after_tax)
    """
    tax, payout, _ = calculate_jackpot_tax(net_profit, multiplier)
    return tax, payout


async def transfer_tax_to_abu_fund(db, tax_amount: int) -> None:
    """
    Transfers casino win tax directly to Abu's Yacht Fund.
    """
    if tax_amount <= 0 or db is None:
        return
    try:
        from common.database import add_to_abu_fund
        await add_to_abu_fund(db, tax_amount)
    except Exception as exc:
        logger.warning("[Casino] transfer_tax_to_abu_fund failed (tax=%s): %s", tax_amount, exc)


SLOT_SYMBOLS = [
    ("👑", 50.0, 4),    # 777 Jackpot: 4 weight (x50.0)
    ("💎", 25.0, 7),    # Diamonds: 7 weight (x25.0, boosted frequency)
    ("🍒", 8.0, 9),     # Cherries: 9 weight (x8.0)
    ("🍋", 4.0, 11),    # Lemons: 11 weight (x4.0)
    ("🍀", 2.5, 13),    # Clovers: 13 weight (x2.5)
    ("💀", 0.0, 9),     # Skulls: 9 weight
]

CASINO_RAID_REASONS = [
    {"reason": "Подпольный игорный клуб накрыл ОМОН с понятыми!", "quote": "«Лицом в пол, суки, работает спецназ!»"},
    {"reason": "В подвал ворвались оперативники ОБЭП!", "quote": "«Все фишки и шекели изъяты как вещдоки!»"},
    {"reason": "Налоговая инспекция Абу конфисковала кассу за неуплату!", "quote": "«Абу забирает своё. Плати налоги, сыч!»"},
]

def check_casino_raid_trigger(balance: int = 0, bet: int = 0) -> Tuple[bool, Optional[Dict[str, str]]]:
    """
    Occasional thematic raid by SOBR / OMON in illegal casinos (rare event: ~1.5% chance on bets >= 500).
    """
    if is_tax_holiday_active():
        return False, None
    if bet < 500:
        return False, None
    if random.random() < 0.015:
        return True, random.choice(CASINO_RAID_REASONS)
    return False, None

CARD_RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]
CARD_SUITS = ["♠️", "♥️", "♦️", "♣️"]

# -----------------------------------------------------------------------------
# Blackjack Mechanics
# -----------------------------------------------------------------------------

def create_deck() -> List[Tuple[str, str]]:
    deck = [(r, s) for s in CARD_SUITS for r in CARD_RANKS]
    random.shuffle(deck)
    return deck


def calculate_hand(hand: List[Tuple[str, str]]) -> int:
    score = 0
    aces = 0
    for rank, _ in hand:
        if rank in ["J", "Q", "K"]:
            score += 10
        elif rank == "A":
            aces += 1
            score += 11
        else:
            score += int(rank)

    while score > 21 and aces > 0:
        score -= 10
        aces -= 1
    return score


def format_hand(hand: List[Tuple[str, str]], hide_dealer_card: bool = False) -> str:
    if not hand:
        return "<i>(нет карт)</i>"
    cards_str = []
    for i, (rank, suit) in enumerate(hand):
        if hide_dealer_card and i == 1:
            cards_str.append("🂠 <b>[ ? ]</b>")
        else:
            cards_str.append(f"🎴 <b>[ {rank}{suit} ]</b>")
    return "  ".join(cards_str)


# Anti-abuse and rate-limiting
CASINO_COOLDOWN_SECONDS = 1.5
SPIN_COOLDOWN_MESSAGE = "⏳ Не части! Колесу нужно остановиться."
user_casino_last_action: Dict[int, float] = {}
user_win_streaks: Dict[int, int] = {}

# In-flight transaction locks to prevent double-clicks and button spam
_user_inflight_locks: Dict[int, asyncio.Lock] = {}
_inflight_in_progress: Dict[int, float] = {}
_inflight_meta_lock = asyncio.Lock()


class CasinoInFlightError(Exception):
    """Выбрасывается при параллельном клике/запросе, пока предыдущее действие в казино не завершено."""
    pass


async def get_user_casino_lock(user_id: int) -> asyncio.Lock:
    """Возвращает или создает per-user asyncio.Lock для сериализации действий в казино."""
    async with _inflight_meta_lock:
        if user_id not in _user_inflight_locks:
            _user_inflight_locks[user_id] = asyncio.Lock()
        return _user_inflight_locks[user_id]


def is_casino_in_flight(user_id: int) -> bool:
    """Проверяет, выполняется ли в данный момент транзакция в казино для указанного пользователя."""
    lock = _user_inflight_locks.get(user_id)
    if lock is not None and lock.locked():
        return True
    return user_id in _inflight_in_progress


@asynccontextmanager
async def casino_in_flight_guard(user_id: int, action_name: str = "spin", timeout: float = 0.0):
    """
    Асинхронный контекстный менеджер защиты от дабл-клика и спама кнопками.
    Блокирует повторное исполнение до завершения текущей транзакции.
    При повторном тапе во время незавершенной операции выбрасывает CasinoInFlightError.
    """
    user_lock = await get_user_casino_lock(user_id)
    if user_lock.locked() and timeout <= 0.0:
        raise CasinoInFlightError("⏳ Предыдущая ставка или вращение ещё обрабатывается! Подождите завершения.")

    acquired = False
    try:
        if timeout > 0.0:
            try:
                await asyncio.wait_for(user_lock.acquire(), timeout=timeout)
                acquired = True
            except asyncio.TimeoutError:
                raise CasinoInFlightError("⏳ Предыдущая ставка или вращение ещё обрабатывается! Подождите завершения.")
        else:
            await user_lock.acquire()
            acquired = True

        _inflight_in_progress[user_id] = time.time()
        yield
    finally:
        _inflight_in_progress.pop(user_id, None)
        if acquired and user_lock.locked():
            user_lock.release()


def check_action_debounce(user_id: int, action: str = "spin", min_interval: float = 1.0) -> Tuple[bool, str]:
    """
    Проверка дебаунса для защиты от спама кнопками.
    Возвращает (is_allowed, error_message).
    """
    now = time.time()
    last = user_casino_last_action.get(user_id, 0.0)
    if now - last < min_interval:
        rem = round(min_interval - (now - last), 1)
        return False, f"⏳ Не части! Подожди {rem} сек. перед следующим действием."
    user_casino_last_action[user_id] = now
    return True, ""


class CooldownResult(tuple):
    """
    Subclass of 2-tuple (is_allowed, remaining_seconds) with .message attribute.
    Provides backwards compatibility for `is_ok, rem = check_casino_cooldown(...)`
    while exposing the friendly anti-autoclicker warning message.
    """
    def __new__(cls, is_allowed: bool, remaining_seconds: float, message: str = ""):
        return super().__new__(cls, (is_allowed, remaining_seconds))

    @property
    def is_allowed(self) -> bool:
        return self[0]

    @property
    def remaining(self) -> float:
        return self[1]

    @property
    def message(self) -> str:
        return SPIN_COOLDOWN_MESSAGE if not self[0] else ""

    def __str__(self) -> str:
        return self.message


def clean_casino_cache():
    """Prunes old timestamps from user_casino_last_action, in-flight trackers and win streaks to avoid unbounded growth."""
    now = time.time()
    cutoff = now - 3600.0
    for uid, ts in list(user_casino_last_action.items()):
        if ts < cutoff:
            user_casino_last_action.pop(uid, None)
    for uid, ts in list(_inflight_in_progress.items()):
        if ts < cutoff:
            _inflight_in_progress.pop(uid, None)
    for uid, lock in list(_user_inflight_locks.items()):
        if not lock.locked() and uid not in user_casino_last_action and uid not in _inflight_in_progress:
            _user_inflight_locks.pop(uid, None)
    if len(user_win_streaks) > 10000:
        for uid in list(user_win_streaks.keys()):
            if uid not in user_casino_last_action and uid not in _inflight_in_progress:
                user_win_streaks.pop(uid, None)


def check_casino_cooldown(user_id: int, cooldown_sec: float = CASINO_COOLDOWN_SECONDS) -> CooldownResult:
    """
    Prevents script-bot hammering and rapid martingale bets.
    Enforces minimum 1.5 second cooldown between bets/spins.
    Returns: CooldownResult(is_allowed, remaining_seconds) with .message warning.
    """
    now = time.time()
    last = user_casino_last_action.get(user_id, 0.0)
    elapsed = now - last
    if elapsed < cooldown_sec:
        rem = round(cooldown_sec - elapsed, 1)
        return CooldownResult(False, rem, SPIN_COOLDOWN_MESSAGE)
    user_casino_last_action[user_id] = now
    if len(user_casino_last_action) > 10000:
        clean_casino_cache()
    return CooldownResult(True, 0.0, "")


def check_spin_cooldown(user_id: int, cooldown_sec: float = CASINO_COOLDOWN_SECONDS) -> Tuple[bool, float, str]:
    """
    Spin cooldown check returning (is_allowed, remaining_seconds, warning_message).
    Friendly warning: '⏳ Не части! Колесу нужно остановиться.'
    """
    res = check_casino_cooldown(user_id, cooldown_sec)
    return res[0], res[1], res.message


def calculate_vip_table_rake(bet: int) -> Tuple[int, int]:
    """
    VIP table fee:
    - If bet > 50,000 ₪: 10% burned rake (deflationary currency sink).
    - If bet >= 2,000 ₪: 2% VIP table fee sent straight to Abu's Fund.
    Returns: (rake_amount, active_bet)
    """
    try:
        b = int(bet) if not (isinstance(bet, float) and (math.isnan(bet) or math.isinf(bet))) else 0
    except (ValueError, TypeError, OverflowError):
        b = 0

    if b <= 0:
        return 0, 0
    if b > 50000:
        rake = max(10, int(b * 0.10))
        return rake, b - rake
    elif b >= 2000:
        if is_tax_holiday_active():
            return 0, b
        rake = max(10, int(b * 0.02))
        return rake, b - rake
    return 0, b


def is_burn_vip_rake(bet: int) -> bool:
    """True if bet is subject to 10% deflationary burn rather than Abu's fund."""
    return bet > 50000


def record_win_streak(user_id: int, is_win: bool) -> int:
    """
    Tracks consecutive wins to apply anti-streak house edge tilt.
    """
    if is_win:
        user_win_streaks[user_id] = user_win_streaks.get(user_id, 0) + 1
    else:
        user_win_streaks[user_id] = 0
    return user_win_streaks.get(user_id, 0)


def get_win_streak(user_id: int) -> int:
    return user_win_streaks.get(user_id, 0)


# -----------------------------------------------------------------------------
# Slots Mechanics
# -----------------------------------------------------------------------------

def roll_slots(user_id: int = 0, balance: int = 0, bet: int = 0) -> Tuple[List[str], float, str]:
    """
    Spins 3 reels based on weighted probability (~94.8% RTP, MMORPG target 92-95%).
    Applies Anti-Streak / High-Roller Tilt if user is on a high win streak (>=5) or balance > 100,000 ₪ (~92.8% RTP).
    Returns: (symbols_list, multiplier, result_title)
    """
    streak = user_win_streaks.get(user_id, 0) if user_id else 0
    is_tilted = streak >= 5 or balance > 100_000

    # Adjust weights if player is on a hot streak or is a highroller (>100k)
    # Balanced anti-streak tilt: keep crown jackpot achievable (target ~92.8% RTP)
    if is_tilted:
        weights = [3, 6, 9, 11, 14, 9]
    else:
        weights = [s[2] for s in SLOT_SYMBOLS]

    symbols = [s[0] for s in SLOT_SYMBOLS]

    reel1 = random.choices(symbols, weights=weights, k=1)[0]
    reel2 = random.choices(symbols, weights=weights, k=1)[0]
    reel3 = random.choices(symbols, weights=weights, k=1)[0]

    reels = [reel1, reel2, reel3]

    def _with_tax(title: str, mult: float) -> str:
        if bet > 0 and mult > 0:
            net_profit = int(bet * mult) - bet
            tax, _, tax_msg = calculate_jackpot_tax(net_profit, multiplier=mult)
            if tax > 0:
                return f"{title}\n{tax_msg}"
        return title

    # Check 3 matching
    if reel1 == reel2 == reel3:
        for sym, mult, _ in SLOT_SYMBOLS:
            if reel1 == sym:
                if sym == "👑":
                    if user_id: record_win_streak(user_id, True)
                    return reels, 50.0, _with_tax("🔥 ДЖЕКПОТ! ТРИ КОРОНЫ 777! 🔥", 50.0)
                elif sym == "💀":
                    if user_id: record_win_streak(user_id, False)
                    return reels, 0.0, "💀 ТРИ ЧЕРЕПА! Полный провал!"
                if user_id: record_win_streak(user_id, True)
                return reels, mult, _with_tax(f"✨ ВЫИГРЫШ: Три в ряд ({sym})! x{mult:.0f}!", mult)

    # Check 2 matching (excluding skulls)
    if (reel1 == reel2 or reel2 == reel3 or reel1 == reel3) and ("💀" not in reels or reels.count("💀") < 2):
        matched_sym = reel1 if reel1 == reel2 or reel1 == reel3 else reel2
        if matched_sym == "👑":
            if user_id: record_win_streak(user_id, True)
            return reels, 4.5, _with_tax("👑 Пара Корон! Отличный занос x4.5!", 4.5)
        elif matched_sym == "💎":
            if user_id: record_win_streak(user_id, True)
            return reels, 2.8, _with_tax("💎 Пара Бриллиантов! Выигрыш x2.8!", 2.8)
        elif matched_sym != "💀":
            if user_id: record_win_streak(user_id, True)
            return reels, 1.8, _with_tax(f"🎉 Пара совпадений ({matched_sym})! x1.8", 1.8)

    if user_id: record_win_streak(user_id, False)
    return reels, 0.0, "💨 Мимо! Попробуй еще раз."


# -----------------------------------------------------------------------------
# Coinflip Mechanics
# -----------------------------------------------------------------------------

def play_coinflip(chosen_side: str, user_id: int = 0, balance: int = 0, bet: int = 0) -> Tuple[str, bool, float, str]:
    """
    Plays 50/50 coinflip with fair ~94% RTP (MMORPG target 92-95%).
    chosen_side: 'heads' ('орел', 'eagle') or 'tails' ('решка')
    Returns: (result_side, is_win, multiplier, text_message)
    """
    streak = user_win_streaks.get(user_id, 0) if user_id else 0
    is_tilted = streak >= 5 or balance > 1_000_000

    if is_tilted:
        win_prob = 0.47  # ~92.1% RTP
    else:
        win_prob = 0.48  # ~94.1% RTP

    side_match = (random.random() < win_prob)

    chosen_is_heads = chosen_side.lower() in ["heads", "орел", "орёл", "eagle", "h"]
    if side_match:
        side = "heads" if chosen_is_heads else "tails"
    else:
        side = "tails" if chosen_is_heads else "heads"

    side_ru = "🦅 ОРЕЛ" if side == "heads" else "👑 РЕШКА"
    is_win = side_match

    if user_id:
        record_win_streak(user_id, is_win)

    mult = 1.96 if is_win else 0.0
    tilt_note = " <i>(Абу подкрутил монетку)</i>" if is_tilted and not is_win else ""
    tax_line = ""
    if is_win and bet > 0:
        net_profit = int(bet * mult) - bet
        tax, _, tax_msg = calculate_jackpot_tax(net_profit, multiplier=mult)
        if tax > 0:
            tax_line = f"\n{tax_msg}"

    title = f"🎉 ПОБЕДА! Выпал {side_ru} (x1.96)!{tax_line}" if is_win else f"💀 ПРОИГРЫШ! Выпал {side_ru}.{tilt_note}"
    return side_ru, is_win, mult, title


# -----------------------------------------------------------------------------
# Russian Roulette on Shekels Mechanics
# -----------------------------------------------------------------------------

ROULETTE_STREAK_MULTS = {
    1: 1.12,  # 83.33% chance * 1.12 = 93.3% RTP
    2: 1.35,  # 69.44% chance * 1.35 = 93.7% RTP
    3: 1.62,  # 57.87% chance * 1.62 = 93.7% RTP
    4: 1.94,  # 48.22% chance * 1.94 = 93.5% RTP
    5: 2.33,  # 40.18% chance * 2.33 = 93.6% RTP
}

def play_russian_roulette_shot(user_id: int, bet: int) -> Tuple[bool, float, int, str]:
    """
    Pulls the trigger in 6-chamber cylinder with 1 bullet (16.67% death).
    Returns: (survived, current_multiplier, current_streak, status_text)
    """
    # 1 out of 6 is bullet
    chamber = random.randint(1, 6)
    is_bullet = (chamber == 1)

    try:
        b_clean = int(bet) if not (isinstance(bet, float) and (math.isnan(bet) or math.isinf(bet))) else MIN_CASINO_BET
    except (ValueError, TypeError, OverflowError):
        b_clean = MIN_CASINO_BET
    b_clean = min(MAX_ROULETTE_BET, max(MIN_CASINO_BET, b_clean))

    session = active_roulette_sessions.get(user_id, {"streak": 0, "bet": b_clean})
    locked_bet = session.get("bet", b_clean) if user_id in active_roulette_sessions else b_clean
    locked_bet = min(MAX_ROULETTE_BET, max(MIN_CASINO_BET, locked_bet))

    if is_bullet:
        active_roulette_sessions.pop(user_id, None)
        return False, 0.0, 0, "💥 БАХ! Пуля пробила череп! Ставка сгорела."

    new_streak = session.get("streak", 0) + 1
    mult = ROULETTE_STREAK_MULTS.get(new_streak, round(0.94 * (1.2 ** new_streak), 2))

    active_roulette_sessions[user_id] = {
        "streak": new_streak,
        "bet": locked_bet,
        "current_mult": mult,
        "last_shot": time.time(),
    }

    win_amt = int(locked_bet * mult)
    net_profit = win_amt - locked_bet
    tax, _, tax_msg = calculate_jackpot_tax(net_profit, multiplier=mult)
    tax_line = f"\n{tax_msg}" if tax > 0 else ""

    return True, mult, new_streak, f"💨 *ЩЁЛК!* Пустая камора! Серия: {new_streak} (Множитель: x{mult:.2f}){tax_line}"


def expire_stale_roulette_sessions(timeout_sec: float = 300.0) -> List[Tuple[int, Dict[str, Any]]]:
    """
    Finds and pops all expired roulette sessions older than timeout_sec.
    Returns list of (user_id, session_data) for auto-cashout.
    """
    now = time.time()
    expired = []
    for user_id, session in list(active_roulette_sessions.items()):
        last_shot = session.get("last_shot", 0.0)
        if now - last_shot >= timeout_sec:
            active_roulette_sessions.pop(user_id, None)
            expired.append((user_id, session))
    return expired


def expire_stale_bj_sessions(timeout_sec: float = 300.0) -> List[Tuple[int, Dict[str, Any], str, int]]:
    """
    Finds and pops all expired blackjack sessions older than timeout_sec.
    Auto-resolves each session by standing the player and playing out the dealer.
    Returns list of (user_id, session_data, outcome_str, payout_amount).
    """
    now = time.time()
    resolved = []
    for user_id, session in list(active_bj_sessions.items()):
        created_at = session.get("created_at", session.get("timestamp", 0.0))
        if now - created_at >= timeout_sec:
            active_bj_sessions.pop(user_id, None)
            bet = int(session.get("bet", 0))
            deck = session.get("deck", [])
            p_hand = session.get("player_hand", [])
            d_hand = session.get("dealer_hand", [])

            # Dealer hits until >= 17
            while calculate_hand(d_hand) < 17 and deck:
                d_hand.append(deck.pop())

            p_score = calculate_hand(p_hand)
            d_score = calculate_hand(d_hand)

            if p_score > 21:
                outcome = "bust"
                payout = 0
            elif d_score > 21 or p_score > d_score:
                outcome = "win"
                payout = bet * 2
            elif p_score == d_score:
                outcome = "push"
                payout = bet
            else:
                outcome = "lose"
                payout = 0

            resolved.append((user_id, session, outcome, payout))
    return resolved


# -----------------------------------------------------------------------------
# Telegram Mini-Games Models (Dice, Football, Basketball, Darts)
# -----------------------------------------------------------------------------

def play_dice(
    bet: int,
    balance: int = 0,
    user_id: int = 0,
    roll_value: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Plays Telegram standard 6-sided dice (🎲).
    Target RTP: ~93.3% (fair MMORPG 92-95%).
    Roll 1-3: Loss (0x)
    Roll 4: Small Win (x1.2)
    Roll 5: Good Win (x2.0)
    Roll 6: Jackpot (x2.4)
    Applies Anti-Streak / High-Roller Tilt if streak >= 5 or balance > 100k.
    """
    valid, _, err = validate_casino_bet(bet, balance if balance > 0 else bet)
    clean_bet = clamp_bet_to_limits(bet, balance if balance > 0 else bet)

    streak = user_win_streaks.get(user_id, 0) if user_id else 0
    is_tilted = streak >= 5 or balance > 100_000

    roll = roll_value if roll_value is not None and 1 <= roll_value <= 6 else random.randint(1, 6)

    if is_tilted:
        mult_map = {1: 0.0, 2: 0.0, 3: 0.0, 4: 1.1, 5: 1.9, 6: 2.2}
    else:
        mult_map = {1: 0.0, 2: 0.0, 3: 0.0, 4: 1.2, 5: 2.0, 6: 2.4}

    mult = mult_map.get(roll, 0.0)
    is_win = mult > 0.0
    if user_id:
        record_win_streak(user_id, is_win)

    payout = int(clean_bet * mult)
    net_profit = max(0, payout - clean_bet)
    tax_amt, actual_profit, tax_msg = calculate_jackpot_tax(net_profit, multiplier=mult)
    actual_payout = (clean_bet + actual_profit) if is_win else 0

    if roll == 6:
        title = "👑 ДЖЕКПОТ НА КОСТЯХ (6)!"
        desc = f"🎲 Выпало максимальное значение <b>6</b>! Занос x{mult}!"
    elif is_win:
        title = f"🎉 ПОБЕДА (выпало {roll})!"
        desc = f"🎲 Удачный бросок: <b>{roll}</b>! Множитель x{mult}."
    else:
        title = f"💨 МИМО (выпало {roll})"
        desc = f"🎲 Выпало <b>{roll}</b>. Ставка сгорела."

    return {
        "value": roll,
        "is_win": is_win,
        "multiplier": mult,
        "bet": clean_bet,
        "payout": actual_payout,
        "net_profit": actual_profit if is_win else -clean_bet,
        "tax_amount": tax_amt,
        "tax_message": tax_msg,
        "title": title,
        "description": desc,
    }


def play_football(
    bet: int,
    balance: int = 0,
    user_id: int = 0,
    value: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Plays Telegram Football/Penalty shoot (⚽).
    Values: 1 to 5 (1=miss wide, 2=goalkeeper save, 3,4=goal, 5=top corner swish).
    Target RTP: ~93.0% (MMORPG target 92-95%).
    Values 1, 2: Miss / Save (0x)
    Values 3, 4: Goal (x1.45)
    Value 5: Top Corner / Гол в девятку (x1.75)
    """
    valid, _, err = validate_casino_bet(bet, balance if balance > 0 else bet)
    clean_bet = clamp_bet_to_limits(bet, balance if balance > 0 else bet)

    streak = user_win_streaks.get(user_id, 0) if user_id else 0
    is_tilted = streak >= 5 or balance > 100_000

    val = value if value is not None and 1 <= value <= 5 else random.randint(1, 5)

    if is_tilted:
        mult_map = {1: 0.0, 2: 0.0, 3: 1.35, 4: 1.35, 5: 1.60}
    else:
        mult_map = {1: 0.0, 2: 0.0, 3: 1.45, 4: 1.45, 5: 1.75}

    mult = mult_map.get(val, 0.0)
    is_win = mult > 0.0
    if user_id:
        record_win_streak(user_id, is_win)

    payout = int(clean_bet * mult)
    net_profit = max(0, payout - clean_bet)
    tax_amt, actual_profit, tax_msg = calculate_jackpot_tax(net_profit, multiplier=mult)
    actual_payout = (clean_bet + actual_profit) if is_win else 0

    if val == 5:
        title = "🔥 ГОЛ В ДЕВЯТКУ!"
        desc = "⚽ Безупречный удар прямо в паутину ворот! Вратарь бессилен! Множитель x" + str(mult) + "!"
    elif val in (3, 4):
        title = "⚽ ГОООЛ!"
        desc = f"⚽ Точный удар в угол ворот! Множитель x{mult}."
    elif val == 2:
        title = "🧤 СЕЙВ ВРАТАРЯ!"
        desc = "⚽ Голкипер в красивом прыжке отразил твой пенальти! Ставка сгорела."
    else:
        title = "💨 МИМО ВОРОТ!"
        desc = "⚽ Мяч просвистел мимо штанги на трибуны! Ставка сгорела."

    return {
        "value": val,
        "is_win": is_win,
        "multiplier": mult,
        "bet": clean_bet,
        "payout": actual_payout,
        "net_profit": actual_profit if is_win else -clean_bet,
        "tax_amount": tax_amt,
        "tax_message": tax_msg,
        "title": title,
        "description": desc,
    }


def play_basketball(
    bet: int,
    balance: int = 0,
    user_id: int = 0,
    value: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Plays Telegram Basketball (🏀).
    Values: 1 to 5 (1,2,3=rim miss/bounce out, 4=basket, 5=clean swish).
    Target RTP: ~93.0% (MMORPG target 92-95%).
    Values 1, 2, 3: Miss (0x) (60%)
    Value 4: Normal Basket (x2.0) (20%)
    Value 5: Clean Swish (x2.65) (20%)
    """
    valid, _, err = validate_casino_bet(bet, balance if balance > 0 else bet)
    clean_bet = clamp_bet_to_limits(bet, balance if balance > 0 else bet)

    streak = user_win_streaks.get(user_id, 0) if user_id else 0
    is_tilted = streak >= 5 or balance > 100_000

    val = value if value is not None and 1 <= value <= 5 else random.randint(1, 5)

    if is_tilted:
        mult_map = {1: 0.0, 2: 0.0, 3: 0.0, 4: 1.85, 5: 2.40}
    else:
        mult_map = {1: 0.0, 2: 0.0, 3: 0.0, 4: 2.0, 5: 2.65}

    mult = mult_map.get(val, 0.0)
    is_win = mult > 0.0
    if user_id:
        record_win_streak(user_id, is_win)

    payout = int(clean_bet * mult)
    net_profit = max(0, payout - clean_bet)
    tax_amt, actual_profit, tax_msg = calculate_jackpot_tax(net_profit, multiplier=mult)
    actual_payout = (clean_bet + actual_profit) if is_win else 0

    if val == 5:
        title = "🔥 ЧИСТЫЙ БРОСОК В КОРЗИНУ (SWISH)!"
        desc = "🏀 Мяч идеально влетел сквозь сетку без касания дужки! Занос x" + str(mult) + "!"
    elif val == 4:
        title = "🏀 ТОЧНОЕ ПОПАДАНИЕ!"
        desc = f"🏀 Мяч ударился о щит и залетел в корзину! Множитель x{mult}."
    else:
        title = "💨 ПРОМАХ ПО КОЛЬЦУ!"
        desc = "🏀 Мяч отскочил от дужки мимо корзины! Ставка сгорела."

    return {
        "value": val,
        "is_win": is_win,
        "multiplier": mult,
        "bet": clean_bet,
        "payout": actual_payout,
        "net_profit": actual_profit if is_win else -clean_bet,
        "tax_amount": tax_amt,
        "tax_message": tax_msg,
        "title": title,
        "description": desc,
    }


def play_darts(
    bet: int,
    balance: int = 0,
    user_id: int = 0,
    value: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Plays Telegram Darts (🎯).
    Values: 1 to 6 (1=miss board, 2,3=outer board, 4=inner board, 5=triple ring, 6=bullseye).
    Target RTP: ~93.3% (MMORPG target 92-95%).
    Values 1, 2, 3: Miss (0x) (50%)
    Value 4: Hit (x1.4) (16.67%)
    Value 5: High Score (x1.8) (16.67%)
    Value 6: Bullseye / В яблочко! (x2.4) (16.67%)
    """
    valid, _, err = validate_casino_bet(bet, balance if balance > 0 else bet)
    clean_bet = clamp_bet_to_limits(bet, balance if balance > 0 else bet)

    streak = user_win_streaks.get(user_id, 0) if user_id else 0
    is_tilted = streak >= 5 or balance > 100_000

    val = value if value is not None and 1 <= value <= 6 else random.randint(1, 6)

    if is_tilted:
        mult_map = {1: 0.0, 2: 0.0, 3: 0.0, 4: 1.25, 5: 1.65, 6: 2.20}
    else:
        mult_map = {1: 0.0, 2: 0.0, 3: 0.0, 4: 1.40, 5: 1.80, 6: 2.40}

    mult = mult_map.get(val, 0.0)
    is_win = mult > 0.0
    if user_id:
        record_win_streak(user_id, is_win)

    payout = int(clean_bet * mult)
    net_profit = max(0, payout - clean_bet)
    tax_amt, actual_profit, tax_msg = calculate_jackpot_tax(net_profit, multiplier=mult)
    actual_payout = (clean_bet + actual_profit) if is_win else 0

    if val == 6:
        title = "🎯 ПРЯМО В ЯБЛОЧКО (BULLSEYE)!"
        desc = "🎯 Дротик вонзился в самый центр мишени! Максимальный занос x" + str(mult) + "!"
    elif val == 5:
        title = "🎯 ТОЧНОЕ ПОПАДАНИЕ В СЕКТОР!"
        desc = f"🎯 Отличный бросок в утроение очков! Множитель x{mult}."
    elif val == 4:
        title = "🎯 ПОПАДАНИЕ В МИШЕНЬ!"
        desc = f"🎯 Дротик в мишени! Множитель x{mult}."
    else:
        title = "💨 ПРОМАХ МИМО МИШЕНИ!"
        desc = "🎯 Дротик улетел в стену! Ставка сгорела."

    return {
        "value": val,
        "is_win": is_win,
        "multiplier": mult,
        "bet": clean_bet,
        "payout": actual_payout,
        "net_profit": actual_profit if is_win else -clean_bet,
        "tax_amount": tax_amt,
        "tax_message": tax_msg,
        "title": title,
        "description": desc,
    }


# -----------------------------------------------------------------------------
# Keyboards & Visuals (Lobbies & In-Game)
# -----------------------------------------------------------------------------

def get_casino_hub_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(text="🎰 Слоты 777", callback_data="cas:menu:slots"),
            InlineKeyboardButton(text="🪙 Монетка 50/50", callback_data="cas:menu:coin"),
        ],
        [
            InlineKeyboardButton(text="🃏 Блэкджек 21", callback_data="cas:menu:bj"),
            InlineKeyboardButton(text="💀 Соло Рулетка", callback_data="cas:menu:roulette"),
        ],
        [
            InlineKeyboardButton(text="❌⭕ Крестики-Нолики", callback_data="cas:menu:ttt"),
            InlineKeyboardButton(text="🎲 PvP Кости 2d6", callback_data="cas:menu:dice"),
        ],
        [
            InlineKeyboardButton(text="💀 Русская Рулетка PvP", callback_data="cas:menu:duel_rr"),
            InlineKeyboardButton(text="💸 Дроп шекелей", callback_data="cas:menu:drop"),
        ],
        [
            InlineKeyboardButton(text="📈 Тотализатор (/bet)", callback_data="bet:hub"),
            InlineKeyboardButton(text="🎤 Баттл (/battle)", callback_data="battle:hub"),
        ],
        [
            InlineKeyboardButton(text="⚖️ Народный суд (/court)", callback_data="court:info"),
        ],
        [
            InlineKeyboardButton(text="🏦 Банк Абу (/bank)", callback_data="bank_main_hub"),
            InlineKeyboardButton(text="🛒 Барахолка (/market)", callback_data="market_main_hub"),
        ],
        [
            InlineKeyboardButton(text="🛒 В Магазин (/shop)", callback_data="shop_main_hub"),
            InlineKeyboardButton(text="💼 На Работу (/work)", callback_data="work_main_hub"),
        ],
        [
            InlineKeyboardButton(text="💳 Мой Кошелек (/wallet)", callback_data="prof_wallet"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ],
        [
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_casino_insufficient_funds_keyboard(balance: int = 0) -> InlineKeyboardMarkup:
    """
    Клавиатура быстрого выхода при недостатке средств в казино (0 ₪ или < MIN_CASINO_BET).
    Предлагает пользователю пойти на работу (/work) или забрать ежедневный бонус (/daily),
    а также вернуться в хаб казино или главное меню.
    """
    buttons = [
        [
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ],
        [
            InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def format_bet_amount(amount: int) -> str:
    if amount >= 1_000_000:
        if amount % 1_000_000 == 0:
            return f"{amount // 1_000_000}M ₪"
        return f"{amount / 1_000_000:.1f}M ₪"
    elif amount >= 1000:
        if amount % 1000 == 0:
            return f"{amount // 1000}k ₪"
        return f"{amount / 1000:.1f}k ₪"
    return f"{amount} ₪"


def get_adaptive_bet_presets(balance: int, current_bet: int = 100, max_limit: int = MAX_CASINO_BET) -> list[int]:
    """
    Возвращает список ставок, которые игрок ДЕЙСТВИТЕЛЬНО может себе позволить (не больше balance и не выше динамического капа).
    """
    ALL_PRESETS = [10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000, 250000, 500000, 1000000]
    eff_bal = max(0, int(balance))
    dynamic_cap = get_max_bet_for_balance(eff_bal)
    effective_max = min(max_limit, dynamic_cap, MAX_CASINO_BET)
    if eff_bal < MIN_CASINO_BET:
        return [MIN_CASINO_BET]
    affordable = [p for p in ALL_PRESETS if p <= eff_bal and p <= effective_max]
    if not affordable:
        return [max(MIN_CASINO_BET, min(eff_bal, effective_max))]
    if len(affordable) <= 5:
        return affordable
    indices = [0, len(affordable)//4, len(affordable)//2, (len(affordable)*3)//4, len(affordable)-1]
    return sorted(list(set(affordable[i] for i in indices)))


# --- SLOTS KEYBOARDS ---

def get_slots_lobby_keyboard(bet: int = 100, balance: int = 10000) -> InlineKeyboardMarkup:
    dynamic_max = min(MAX_CASINO_BET, get_max_bet_for_balance(balance))
    bet = min(dynamic_max, max(MIN_CASINO_BET, bet))
    presets = get_adaptive_bet_presets(balance, bet, dynamic_max)
    preset_row = [
        InlineKeyboardButton(text=format_bet_amount(p), callback_data=f"cas:slots:lobby:{p}")
        for p in presets
    ]
    spin_text = f"🎰 Крутить барабан ({format_shekels(bet)})"
    buttons = [
        [InlineKeyboardButton(text=spin_text, callback_data=f"cas:slots:spin:{bet}")],
        preset_row,
    ]
    if balance < MIN_CASINO_BET:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.append([
        InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_slots_keyboard(bet: int, balance: int = 10000) -> InlineKeyboardMarkup:
    dynamic_max = min(MAX_CASINO_BET, get_max_bet_for_balance(balance))
    bet = min(dynamic_max, max(MIN_CASINO_BET, bet))
    doubled = min(dynamic_max, bet * 2)
    top_row = [InlineKeyboardButton(text=f"🔄 Крутить снова ({format_shekels(bet)})", callback_data=f"cas:slots:spin:{bet}")]
    if doubled <= balance and doubled <= dynamic_max and doubled > bet:
        top_row.append(InlineKeyboardButton(text=f"2x Ставка ({format_shekels(doubled)})", callback_data=f"cas:slots:spin:{doubled}"))

    presets = get_adaptive_bet_presets(balance, bet, dynamic_max)
    preset_row = [
        InlineKeyboardButton(text=format_bet_amount(p), callback_data=f"cas:slots:spin:{p}")
        for p in presets
    ]
    buttons = [
        top_row,
        preset_row,
    ]
    if balance < MIN_CASINO_BET:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.append([
        InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# --- COINFLIP KEYBOARDS ---

def get_coinflip_lobby_keyboard(bet: int = 100, balance: int = 10000) -> InlineKeyboardMarkup:
    dynamic_max = min(MAX_CASINO_BET, get_max_bet_for_balance(balance))
    bet = min(dynamic_max, max(MIN_CASINO_BET, bet))
    presets = get_adaptive_bet_presets(balance, bet, dynamic_max)
    preset_row = [
        InlineKeyboardButton(text=format_bet_amount(p), callback_data=f"cas:coin:lobby:{p}")
        for p in presets
    ]
    buttons = [
        [
            InlineKeyboardButton(text=f"🦅 На Орла ({format_shekels(bet)})", callback_data=f"cas:coin:heads:{bet}"),
            InlineKeyboardButton(text=f"👑 На Решку ({format_shekels(bet)})", callback_data=f"cas:coin:tails:{bet}"),
        ],
        preset_row,
    ]
    if balance < MIN_CASINO_BET:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.append([
        InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_coinflip_keyboard(bet: int, balance: int = 10000) -> InlineKeyboardMarkup:
    dynamic_max = min(MAX_CASINO_BET, get_max_bet_for_balance(balance))
    bet = min(dynamic_max, max(MIN_CASINO_BET, bet))
    doubled = min(dynamic_max, bet * 2)
    presets = get_adaptive_bet_presets(balance, bet, dynamic_max)
    preset_row = [
        InlineKeyboardButton(text=format_bet_amount(p), callback_data=f"cas:coin:preset:{p}")
        for p in presets
    ]
    ctrl_row = []
    if doubled <= balance and doubled <= dynamic_max and doubled > bet:
        ctrl_row.append(InlineKeyboardButton(text=f"x2 Ставка ({format_shekels(doubled)})", callback_data=f"cas:coin:preset:{doubled}"))

    buttons = [
        [
            InlineKeyboardButton(text=f"🦅 Орел ({format_shekels(bet)})", callback_data=f"cas:coin:heads:{bet}"),
            InlineKeyboardButton(text=f"👑 Решка ({format_shekels(bet)})", callback_data=f"cas:coin:tails:{bet}"),
        ],
    ]
    if ctrl_row:
        buttons.append(ctrl_row)
    buttons.append(preset_row)
    if balance < MIN_CASINO_BET:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.append([
        InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# --- BLACKJACK KEYBOARDS ---

def get_blackjack_lobby_keyboard(bet: int = 100, balance: int = 10000) -> InlineKeyboardMarkup:
    dynamic_max = min(MAX_CASINO_BET, get_max_bet_for_balance(balance))
    bet = min(dynamic_max, max(MIN_CASINO_BET, bet))
    presets = get_adaptive_bet_presets(balance, bet, dynamic_max)
    preset_row = [
        InlineKeyboardButton(text=format_bet_amount(p), callback_data=f"cas:bj:lobby:{p}")
        for p in presets
    ]
    half_bet = max(MIN_CASINO_BET, bet // 2)
    double_bet = min(dynamic_max, min(balance, bet * 2)) if balance >= bet * 2 else bet
    max_bet = max(MIN_CASINO_BET, min(dynamic_max, balance))

    ctrl_row = [
        InlineKeyboardButton(text="½", callback_data=f"cas:bj:lobby:{half_bet}"),
        InlineKeyboardButton(text="2x", callback_data=f"cas:bj:lobby:{double_bet}"),
        InlineKeyboardButton(text="💰 ВА-БАНК", callback_data=f"cas:bj:lobby:{max_bet}"),
    ]
    buttons = [
        [InlineKeyboardButton(text=f"🃏 Раздать карты ({format_shekels(bet)})", callback_data=f"cas:bj:start:{bet}")],
        preset_row,
        ctrl_row,
    ]
    if balance < MIN_CASINO_BET:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.append([
        InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_blackjack_keyboard(bet: int, can_double: bool = True) -> InlineKeyboardMarkup:
    row1 = [
        InlineKeyboardButton(text="🃏 Взять карту (+1)", callback_data=f"cas:bj:hit:{bet}"),
        InlineKeyboardButton(text="✋ Хватит (Стоп)", callback_data=f"cas:bj:stand:{bet}"),
    ]
    if can_double:
        row1.append(InlineKeyboardButton(text="💥 Дабл x2", callback_data=f"cas:bj:double:{bet}"))

    buttons = [
        row1,
        [
            InlineKeyboardButton(text="🏳️ Сдаться (-50%)", callback_data=f"cas:bj:surrender:{bet}"),
            InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        ],
        [
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_blackjack_replay_keyboard(bet: int = 100, balance: int = 10000) -> InlineKeyboardMarkup:
    dynamic_max = min(MAX_CASINO_BET, get_max_bet_for_balance(balance))
    bet = min(dynamic_max, max(MIN_CASINO_BET, bet))
    double_bet = min(dynamic_max, min(balance, bet * 2)) if balance >= bet * 2 else bet
    top_row = [InlineKeyboardButton(text=f"🔄 Повторить ({format_shekels(bet)})", callback_data=f"cas:bj:start:{bet}")]
    if balance >= bet * 2 and double_bet > bet:
        top_row.append(InlineKeyboardButton(text=f"⚡ Удвоить ({format_shekels(double_bet)})", callback_data=f"cas:bj:start:{double_bet}"))
    buttons = [
        top_row,
        [
            InlineKeyboardButton(text="⚙️ Выбрать ставку", callback_data=f"cas:bj:lobby:{bet}"),
            InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        ],
    ]
    if balance < MIN_CASINO_BET or balance < bet:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.append([
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# --- RUSSIAN ROULETTE KEYBOARDS ---

def get_roulette_lobby_keyboard(bet: int = 100, balance: int = 10000) -> InlineKeyboardMarkup:
    dynamic_max = min(MAX_ROULETTE_BET, get_max_bet_for_balance(balance))
    bet = min(dynamic_max, max(MIN_CASINO_BET, bet))
    presets = get_adaptive_bet_presets(balance, bet, dynamic_max)
    preset_row = [
        InlineKeyboardButton(text=format_bet_amount(p), callback_data=f"cas:roulette:lobby:{p}")
        for p in presets
    ]
    buttons = [
        [InlineKeyboardButton(text=f"💥 Взвести курок ({format_shekels(bet)})", callback_data=f"cas:roulette:shoot:{bet}")],
        preset_row,
    ]
    if balance < MIN_CASINO_BET:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.append([
        InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_roulette_keyboard(bet: int, current_mult: float) -> InlineKeyboardMarkup:
    win_amount = int(bet * current_mult)
    buttons = [
        [
            InlineKeyboardButton(text="💥 Нажать на спуск еще раз!", callback_data=f"cas:roulette:shoot:{bet}"),
        ],
        [
            InlineKeyboardButton(text=f"💰 Забрать {format_shekels(win_amount)} (x{current_mult:.2f})", callback_data=f"cas:roulette:cashout:{bet}"),
        ],
        [
            InlineKeyboardButton(text="◀️ Назад в Казино", callback_data="cas:hub"),
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)
