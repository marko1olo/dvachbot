# -*- coding: utf-8 -*-
"""
bank_engine.py — Bank of Abu / Protected Safe Engine (Банк Абу и Сейф) for DvachBot.
Handles dynamic continuous per-second interest calculations, 3 deposit tiers
(Sych 0.5% flex, Skuf 2.5% 3-day term, MMM Abu 6.0% pyramid), atomic deposits and withdrawals,
robbery safe insulation, fee/penalty calculations, and user bank portfolio summaries.
"""

import html
import json
import logging
import math
import os
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from aiogram import F, Router, types
from aiogram.filters import Command, BaseFilter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from common.db_pool import db_transaction, get_pool
from common.season_config import is_tax_holiday_active
from common.database import (
    add_to_abu_fund,
    add_user_global_balance,
    deduct_user_global_balance,
    get_user_global_balance,
    record_user_transaction,
)

logger = logging.getLogger("bank_engine")

def _strip_html_tags(text: Any) -> str:
    """Strips HTML tags for plain-text Telegram callback alerts."""
    return re.sub(r"<[^>]+>", "", str(text or ""))


def _format_bank_html_err(err: Any, fallback: str = "ошибка операции") -> str:
    """Keeps trusted bank HTML markup while escaping arbitrary untrusted strings."""
    raw = str(err or fallback)
    if any(tag in raw for tag in ("<b>", "</b>", "<code>", "</code>", "<i>", "</i>")):
        escaped = html.escape(raw)
        for tag in ("b", "code", "i"):
            escaped = escaped.replace(f"&lt;{tag}&gt;", f"<{tag}>").replace(f"&lt;/{tag}&gt;", f"</{tag}>")
        return escaped
    return html.escape(raw)


bank_router = Router(name="bank_router")
router = bank_router  # Alias for backward compatibility

# -----------------------------------------------------------------------------
# Banking Tiers Specification
# -----------------------------------------------------------------------------

BANK_TIERS: Dict[str, Dict[str, Any]] = {
    "sych": {
        "id": "sych",
        "name": "📦 Сейф Сыча (Flexible)",
        "short_name": "Сейф Сыча",
        "daily_rate": 0.005,           # 0.5% в сутки (0.005 / 86400 в сек)
        "lockup_seconds": 0,           # Снятие в любой момент
        "withdrawal_fee_pct": 0.01,    # 1.0% комиссия банка на снятие
        "early_penalty_pct": 0.0,
        "default_risk_pct": 0.0,       # 0% риск дефолта
        "default_loss_pct": 0.0,
        "min_deposit": 10.0,
        "desc": "Бессрочный сейф с защитой от грабежей (/rob). Доходность 0.5%/сутки. Снятие в любой момент с комиссией 1%.",
        "icon": "📦",
    },
    "skuf": {
        "id": "skuf",
        "name": "🍺 Депозит Скуфа (3-Day Term)",
        "short_name": "Депозит Скуфа",
        "daily_rate": 0.025,           # 2.5% в сутки (0.025 / 86400 в сек, 7.5% за 3 дня)
        "lockup_seconds": 72 * 3600,   # 72 часа (259 200 сек)
        "withdrawal_fee_pct": 0.0,     # 0% комиссия по истечении срока
        "early_penalty_pct": 0.03,     # Штраф 3% от тела вклада + 100% сгорание процентов при досрочном снятии
        "default_risk_pct": 0.0,       # 0% риск дефолта
        "default_loss_pct": 0.0,
        "min_deposit": 50.0,
        "desc": "Срочный вклад на 3 дня (72ч). Доходность 2.5%/сутки (7.5% за срок). При досрочном снятии: потеря всех % и штраф 3% от тела вклада.",
        "icon": "🍺",
    },
    "mmm_abu": {
        "id": "mmm_abu",
        "name": "🚀 Пирамида МММ Абу (High-Yield)",
        "short_name": "МММ Абу",
        "daily_rate": 0.060,           # 6.0% в сутки (0.060 / 86400 в сек)
        "lockup_seconds": 24 * 3600,   # 24 часа (86 400 сек)
        "withdrawal_fee_pct": 0.0,     # 0% штатная комиссия
        "early_penalty_pct": 0.10,     # Штраф при досрочном снятии (если разрешено)
        "default_risk_pct": 0.03,      # 3% вероятность облавы ОБЭП / дефолта
        "default_loss_pct": 0.50,      # 50% конфискация при дефолте
        "min_deposit": 100.0,
        "desc": "Сверхдоходная пирамида Абу. Доходность 6.0%/сутки. Заморозка 24ч. При выводе 3% шанс облавы ОБЭП с конфискацией 50% депозита.",
        "icon": "🚀",
    },
}

# Маппинг синонимов и алиасов
TIER_ALIASES: Dict[str, str] = {
    "sych": "sych",
    "flexible": "sych",
    "safe_sych": "sych",
    "сыч": "sych",
    "сейф": "sych",
    "skuf": "skuf",
    "term_3d": "skuf",
    "deposit_skuf": "skuf",
    "скуф": "skuf",
    "mmm_abu": "mmm_abu",
    "mmm": "mmm_abu",
    "pyramid": "mmm_abu",
    "ммм": "mmm_abu",
    "пирамида": "mmm_abu",
}


def normalize_tier_id(tier_id: str) -> Optional[str]:
    """
    Нормализует идентификатор тарифа, преобразуя синонимы в канонический tier_id.
    """
    if not tier_id:
        return None
    clean = tier_id.lower().strip()
    return TIER_ALIASES.get(clean)


def get_tier_info(tier_id: str) -> Optional[Dict[str, Any]]:
    """
    Возвращает конфигурацию банковского тарифа.
    """
    canon = normalize_tier_id(tier_id)
    if canon and canon in BANK_TIERS:
        return BANK_TIERS[canon]
    return None


def format_remaining_time(seconds: int | float) -> str:
    """
    Форматирует секунды в человекочитаемую строку:
    - 45 -> "45 сек."
    - 135 -> "2 мин. 15 сек."
    - 1800 -> "30 мин."
    - 8124 -> "2 ч. 15 мин."
    - 259200 -> "3 дн." (или "3 дн. 2 ч.")
    - <= 0 -> "0 сек."
    """
    try:
        sec = int(round(float(seconds)))
    except (ValueError, TypeError, OverflowError):
        return "0 сек."

    if sec <= 0:
        return "0 сек."

    if sec < 60:
        return f"{sec} сек."

    if sec < 3600:
        m = sec // 60
        s = sec % 60
        if s > 0 and m < 10:
            return f"{m} мин. {s} сек."
        return f"{m} мин."

    h = sec // 3600
    m = (sec % 3600) // 60
    if h >= 24:
        d = h // 24
        rem_h = h % 24
        if rem_h > 0:
            return f"{d} дн. {rem_h} ч."
        return f"{d} дн."

    if m > 0:
        return f"{h} ч. {m} мин."
    return f"{h} ч."


# -----------------------------------------------------------------------------
# User Pending Deposit State Tracking & Amount Parsers
# -----------------------------------------------------------------------------

USER_PENDING_BANK_DEPOSIT: Dict[int, Dict[str, Any]] = {}
PENDING_DEPOSIT_TTL_SEC: float = 300.0  # 5 минут ожидание ввода суммы


def set_user_pending_deposit(user_id: int, tier_id: str, chat_id: int = 0, board_id: str = "b") -> None:
    """Запоминает выбранный пользователем тариф для ввода произвольной суммы из чата."""
    now = time.time()
    # Prune expired entries to prevent unbounded memory growth
    if len(USER_PENDING_BANK_DEPOSIT) > 50:
        expired = [uid for uid, data in USER_PENDING_BANK_DEPOSIT.items() if now > data.get("expires_at", 0)]
        for uid in expired:
            USER_PENDING_BANK_DEPOSIT.pop(uid, None)

    USER_PENDING_BANK_DEPOSIT[user_id] = {
        "tier_id": normalize_tier_id(tier_id) or "sych",
        "chat_id": chat_id,
        "board_id": board_id or "b",
        "expires_at": now + PENDING_DEPOSIT_TTL_SEC,
    }


def get_user_pending_deposit(user_id: int) -> Optional[Dict[str, Any]]:
    """Возвращает активное состояние ожидания ввода суммы, если не истёк TTL."""
    pending = USER_PENDING_BANK_DEPOSIT.get(user_id)
    if not pending:
        return None
    if time.time() > pending.get("expires_at", 0):
        USER_PENDING_BANK_DEPOSIT.pop(user_id, None)
        return None
    return pending


def clear_user_pending_deposit(user_id: int) -> None:
    """Сбрасывает ожидание ввода суммы."""
    USER_PENDING_BANK_DEPOSIT.pop(user_id, None)


def parse_deposit_amount(raw_text: str, wallet_balance: float) -> Optional[float]:
    """
    Парсит произвольный ввод суммы из чата:
    - Числа: 50000, 1000, 150.50, 150,50, "50 000"
    - Сокращения: 50k, 50к, 1.5m, 1.5м, 50кк, 50kk
    - Проценты: 25%, 50%, 75%, 100%
    - Ключевые слова: all, все, всё, макс, max, пол, половина, half, треть, четверть
    - Валютные суффиксы: 50000 ₪, 1000 руб, 500 шекелей, 500р
    Возвращает float > 0 или None при ошибке парсинга.
    """
    if not raw_text or not isinstance(raw_text, str):
        return None

    txt = raw_text.strip().lower()

    # Сначала заменяем сленговые миллионные сокращения кк / kk
    txt = re.sub(r'(\d+)\s*(?:кк|kk)', r'\g<1>m', txt)
    txt = txt.replace("кк", "m").replace("kk", "m")

    # Убираем валютные знаки и слова с аккуратной обработкой 'р' (чтобы не портить 'треть', 'четверть')
    currency_patterns = [
        r'\b(?:шекелей|шекеля|шекель|шекели|шек|рублей|рубля|руб|р\.)\b',
        r'(?<=\d)\s*(?:р|₪|\$)',
        r'[₪\$]',
    ]
    for pat in currency_patterns:
        txt = re.sub(pat, "", txt)

    # Сжимаем тысячи с запятой: "100,000" -> "100000", сохраняя десятичные "150,50" -> "150.50"
    txt = re.sub(r'(?<=\d),(?=\d{3}(?:\D|$))', '', txt)
    # Убираем внутренние пробелы между цифрами (например: "50 000" -> "50000") и приводим запятую к точке
    txt = re.sub(r'(?<=\d)\s+(?=\d)', '', txt).replace(" ", "").replace(",", ".")

    if not txt:
        return None

    if txt in ("nan", "+nan", "-nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
        return None

    # Ключевые слова
    if txt in ("all", "все", "всё", "макс", "max", "весь", "всю"):
        return max(0.0, float(wallet_balance))
    if txt in ("half", "пол", "половина", "половину"):
        return max(0.0, round(wallet_balance * 0.5, 2))
    if txt in ("треть",):
        return max(0.0, round(wallet_balance / 3.0, 2))
    if txt in ("четверть",):
        return max(0.0, round(wallet_balance * 0.25, 2))

    # Проценты
    if txt.endswith("%"):
        try:
            pct_val = float(txt[:-1])
            if math.isnan(pct_val) or math.isinf(pct_val) or pct_val <= 0 or pct_val > 100:
                return None
            if pct_val >= 99.999:
                return max(0.0, float(wallet_balance))
            return max(0.0, round(wallet_balance * (pct_val / 100.0), 2))
        except (ValueError, OverflowError):
            return None

    # k / m суффиксы и числа со знаками (+100, +50к)
    try:
        if txt.endswith("k") or txt.endswith("к"):
            val = float(txt[:-1]) * 1000.0
        elif txt.endswith("m") or txt.endswith("м"):
            val = float(txt[:-1]) * 1000000.0
        else:
            val = float(txt)
        if math.isnan(val) or math.isinf(val) or val <= 0:
            return None
        if val > 1_000_000_000:
            return None
        res = round(val, 2)
        if res <= 0:
            return None
        return res
    except (ValueError, OverflowError):
        return None


def parse_amount_and_tier(raw_text: str, default_tier: str = "sych") -> Optional[Tuple[str, str]]:
    """
    Проверяет, содержит ли входящее сообщение из чата валидный ввод суммы для депозита,
    и опционально упоминание тарифа (skuf, sych, mmm).
    Возвращает кортеж (amount_str, detected_tier) или None, если текст не является суммой.
    """
    if not raw_text or not isinstance(raw_text, str):
        return None

    text = raw_text.strip()
    if not text or text.startswith("/"):
        return None

    # Сжимаем пробелы между цифрами ("1 000 000" -> "1000000")
    text = re.sub(r'(?<=\d)\s+(?=\d)', '', text)

    tokens = text.split()
    if len(tokens) > 5:
        return None  # Обычные длинные посты борды игнорируются

    detected_tier = default_tier
    remaining_tokens = []
    ignore_words = {
        "в", "на", "во", "to", "in", "into",
        "вклад", "депозит", "деп", "dep", "deposit",
        "положить", "внести", "закинуть", "кинуть", "вложить", "сохранить", "спрятать",
        "банк", "bank", "шекелей", "рублей", "руб", "шек"
    }

    for tok in tokens:
        clean_tok = tok.lower().strip(".,!?:;()[]{}")
        norm_t = normalize_tier_id(clean_tok)
        if norm_t:
            detected_tier = norm_t
        elif clean_tok in ignore_words:
            continue
        else:
            remaining_tokens.append(tok)

    if not remaining_tokens:
        return None

    amt_candidate = " ".join(remaining_tokens)
    # Проверяем, парсится ли кандидат в сумму при тестовом балансе
    test_parsed = parse_deposit_amount(amt_candidate, 1000000.0)
    if test_parsed is None or test_parsed <= 0:
        return None

    return amt_candidate, detected_tier


class PendingBankDepositFilter(BaseFilter):
    """
    Фильтр aiogram для перехвата ввода суммы в чат, когда пользователь
    находится на экране выбора/оформления вклада в Банке Абу.
    Если пользователь не оформляет депозит или ввёл не сумму — возвращает False,
    пропуская сообщение дальше по цепочке роутеров к борде.
    """
    async def __call__(self, message: types.Message) -> bool | dict:
        if not message.text or message.text.startswith("/"):
            return False
        user_id = message.from_user.id if message.from_user else message.chat.id
        pending = get_user_pending_deposit(user_id)
        if not pending:
            return False

        # Prevent cross-chat interception, but allow private chat (DM) fallback:
        target_chat_id = pending.get("chat_id")
        if target_chat_id and message.chat.id != target_chat_id and message.chat.type != "private":
            return False

        parsed = parse_amount_and_tier(message.text, default_tier=pending.get("tier_id", "sych"))
        if parsed is None:
            return False

        amt_str, detected_tier = parsed
        return {
            "pending_deposit": pending,
            "amount_str": amt_str,
            "detected_tier": detected_tier,
        }


# -----------------------------------------------------------------------------
# Dynamic Continuous Interest Calculator
# -----------------------------------------------------------------------------

def calculate_deposit_state(deposit: Dict[str, Any], current_ts: Optional[float] = None) -> Dict[str, Any]:
    """
    Вычисляет динамическое непрерывное начисление процентов депозита до секунды:
    - principal: тело вклада
    - daily_rate: суточная ставка (например, 0.005 = 0.5%)
    - elapsed_seconds: секунд с момента last_accrual_at
    - instant_accrual = principal * (daily_rate / 86400.0) * elapsed_seconds
    - total_accrued = accrued_interest + instant_accrual
    - total_value = principal + total_accrued
    - is_locked = current_ts < locked_until
    - remaining_lock_sec = max(0, locked_until - current_ts)
    Возвращает словарь с полными актуальными данными.
    """
    if not isinstance(deposit, dict):
        deposit = {}
    now = float(current_ts if current_ts is not None else time.time())
    if math.isnan(now) or math.isinf(now):
        now = time.time()

    tier_id = deposit.get("tier_id", "sych")
    tier_info = get_tier_info(tier_id) or BANK_TIERS["sych"]

    principal = float(deposit.get("principal", 0.0))
    if math.isnan(principal) or math.isinf(principal) or principal < 0:
        principal = 0.0
    daily_rate = float(deposit.get("daily_rate", tier_info["daily_rate"]))
    if math.isnan(daily_rate) or math.isinf(daily_rate) or daily_rate < 0:
        daily_rate = float(tier_info["daily_rate"])
    base_accrued = float(deposit.get("accrued_interest", 0.0))
    if math.isnan(base_accrued) or math.isinf(base_accrued) or base_accrued < 0:
        base_accrued = 0.0

    last_accrual = float(deposit.get("last_accrual_at") or deposit.get("created_at") or now)
    if math.isnan(last_accrual) or math.isinf(last_accrual):
        last_accrual = now
    elapsed_seconds = max(0.0, now - last_accrual)

    created_at = float(deposit.get("created_at") or now)
    if math.isnan(created_at) or math.isinf(created_at):
        created_at = now
    locked_until = float(deposit.get("locked_until") or created_at)
    if math.isnan(locked_until) or math.isinf(locked_until):
        locked_until = created_at
    is_locked = now < locked_until
    remaining_lock_sec = max(0.0, locked_until - now)

    # Для срочных вкладов («skuf», «mmm_abu»): по истечении срока блокировки (или при битом locked_until <= created_at)
    # ставка переводится на базовую ставку сейфа «sych» (0.5%/сутки).
    # При нулевом теле вклада (principal <= 0) начисление новых процентов полностью останавливается
    # (накопленный ранее accrued_interest сохраняется без списания).
    canon_tier = tier_info["id"]
    effective_daily_rate = daily_rate
    if principal <= 0.0:
        effective_daily_rate = 0.0
        instant_accrual = 0.0
    elif canon_tier in ("skuf", "mmm_abu"):
        post_lock_rate = BANK_TIERS["sych"]["daily_rate"]
        if locked_until <= created_at:
            effective_daily_rate = min(daily_rate, post_lock_rate)
            instant_accrual = principal * (effective_daily_rate / 86400.0) * elapsed_seconds
        elif now <= locked_until:
            instant_accrual = principal * (daily_rate / 86400.0) * elapsed_seconds
        elif last_accrual >= locked_until:
            effective_daily_rate = post_lock_rate
            instant_accrual = principal * (post_lock_rate / 86400.0) * elapsed_seconds
        else:
            effective_daily_rate = post_lock_rate
            sec_locked = max(0.0, locked_until - last_accrual)
            sec_post = max(0.0, now - locked_until)
            instant_accrual = (
                principal * (daily_rate / 86400.0) * sec_locked
                + principal * (post_lock_rate / 86400.0) * sec_post
            )
    else:
        rate_per_sec = daily_rate / 86400.0
        instant_accrual = principal * rate_per_sec * elapsed_seconds

    total_accrued = base_accrued + instant_accrual
    total_value = principal + total_accrued

    return {
        "id": deposit.get("id"),
        "user_id": deposit.get("user_id"),
        "board_id": deposit.get("board_id", "b"),
        "tier_id": tier_info["id"],
        "tier_name": tier_info["name"],
        "short_name": tier_info["short_name"],
        "principal": principal,
        "daily_rate": effective_daily_rate,
        "created_at": created_at,
        "locked_until": locked_until,
        "last_accrual_at": last_accrual,
        "accrued_interest": round(total_accrued, 2),
        "total_value": round(total_value, 2),
        "is_locked": is_locked,
        "remaining_lock_sec": int(remaining_lock_sec),
        "remaining_lock_text": format_remaining_time(remaining_lock_sec),
        "elapsed_seconds": int(elapsed_seconds),
        "status": deposit.get("status", "active"),
        "withdrawn_at": deposit.get("withdrawn_at"),
        "withdrawn_amount": deposit.get("withdrawn_amount", 0.0),
    }


# -----------------------------------------------------------------------------
# Atomic Deposit & Withdrawal Operations
# -----------------------------------------------------------------------------

async def create_bank_deposit(
    db,
    user_id: int,
    board_id: Optional[str],
    tier_id: str,
    amount: float
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    """
    Атомарно создает банковский депозит:
    1. Проверяет корректность суммы и минимальный порог тарифа.
    2. Списывает сумму с баланса кошелька пользователя.
    3. Создает запись в BankDeposits.
    4. Записывает транзакцию в UserTransactions.
    Возвращает (success: bool, deposit_dict: Optional[dict], error_msg: str).
    """
    if not isinstance(amount, (int, float)) or math.isnan(amount) or math.isinf(amount) or amount <= 0:
        return False, None, "Сумма депозита должна быть положительным числом больше 0 ₪."
    if amount > 1_000_000_000:
        return False, None, "Максимальная сумма разового вклада — 1 000 000 000 ₪."

    canon_tier = normalize_tier_id(tier_id)
    if not canon_tier or canon_tier not in BANK_TIERS:
        return False, None, f"Неизвестный банковский тариф: {tier_id}."

    tier_info = BANK_TIERS[canon_tier]
    min_dep = tier_info["min_deposit"]
    if amount < min_dep:
        return False, None, f"Минимальная сумма для тарифа «{tier_info['short_name']}» составляет {min_dep:,.0f} ₪."

    b_id = board_id or "b"
    amount = round(float(amount), 2)
    if amount <= 0:
        return False, None, "Сумма депозита должна быть положительным числом больше 0 ₪."
    now = time.time()
    locked_until = now + float(tier_info["lockup_seconds"])

    async with db_transaction(db):
        MAX_ACTIVE_DEPOSITS_PER_USER = int(os.getenv("BOT_MAX_ACTIVE_DEPOSITS", "100"))
        async with db.execute(
            "SELECT COUNT(*) FROM BankDeposits WHERE user_id = ? AND status = 'active'",
            (user_id,)
        ) as c:
            row = await c.fetchone()
            active_count = row[0] if row and row[0] is not None else 0

        if active_count >= MAX_ACTIVE_DEPOSITS_PER_USER:
            return False, None, f"Достигнут лимит активных вкладов ({active_count}/{MAX_ACTIVE_DEPOSITS_PER_USER} шт). Снимите старые вклады перед открытием новых."

        # Security checks: розыск (с авто-сбросом истёкшего срока) и меченые шекели
        from common.bot_helpers import _get_user_active_items
        ai_data = await _get_user_active_items(db, user_id, b_id)
        try:
            from criminal_syndicate_engine import apply_wanted_decay, check_and_release_sentence_served
            if await check_and_release_sentence_served(db, user_id, b_id, ai_data, current_ts=now):
                ai_data = await _get_user_active_items(db, user_id, b_id)
            elif apply_wanted_decay(ai_data, current_ts=now):
                from criminal_syndicate_engine import sync_user_criminal_status
                await sync_user_criminal_status(db, user_id, ai_data)
        except Exception as e:
            logger.debug(f"[create_bank_deposit] Wanted decay check error for {user_id}: {e}")

        wanted_stars = int(ai_data.get("wanted_stars", 0) or 0)
        if wanted_stars >= 5:
            return False, None, (
                f"🚨 <b>СЛУЖБА БЕЗОПАСНОСТИ БАНКА АБУ:</b>\n"
                f"Вы находитесь в федеральном розыске ({wanted_stars}★)!\n"
                f"Все банковские операции заблокированы финансовой разведкой.\n"
                f"Сбросьте розыск через взятку (<code>/bribe_cop</code>) или отсидите срок!"
            )

        try:
            dirty_amt = float(ai_data.get("dirty_balance", 0.0) or 0.0)
        except (ValueError, TypeError, OverflowError):
            dirty_amt = 0.0
        if not math.isfinite(dirty_amt) or dirty_amt < 0.0:
            dirty_amt = 0.0
        cur_bal = await get_user_global_balance(db, user_id)
        effective_dirty = dirty_amt if dirty_amt >= 1.0 else 0.0
        clean_bal = max(0.0, cur_bal - effective_dirty)
        if dirty_amt >= 1.0 and amount > clean_bal:
            return False, None, (
                f"⛔ <b>СЛУЖБА БЕЗОПАСНОСТИ БАНКА АБУ:</b>\n"
                f"Купюры светятся спецкраской после грабежа (меченых денег: {int(dirty_amt):,} ₪)!\n"
                f"Банк Абу не принимает грязный нал. Сначала отмой шекели через <code>/launder</code>!"
            )

        # Auto-clamp micro float discrepancy (epsilon tolerance up to 0.01)
        if amount > cur_bal and (amount - cur_bal) <= 0.01:
            amount = round(cur_bal, 2)
        if amount < min_dep:
            return False, None, f"Минимальная сумма для тарифа «{tier_info['short_name']}» составляет {min_dep:,.0f} ₪."

        ok, _ = await deduct_user_global_balance(db, user_id, b_id, amount)
        if not ok:
            cur_bal = await get_user_global_balance(db, user_id)
            return False, None, f"Недостаточно шекелей в кошельке (баланс: {cur_bal:,.0f} ₪, требуется: {amount:,.0f} ₪)."

        async with db.execute(
            """
            INSERT INTO BankDeposits (
                user_id, board_id, tier_id, principal, daily_rate,
                created_at, locked_until, last_accrual_at, accrued_interest, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'active')
            """,
            (
                user_id,
                b_id,
                canon_tier,
                amount,
                tier_info["daily_rate"],
                now,
                locked_until,
                now,
            )
        ) as cursor:
            dep_id = cursor.lastrowid

        await record_user_transaction(
            db,
            user_id,
            -amount,
            "bank",
            f"Депозит в Банк Абу: {tier_info['short_name']} (вклад #{dep_id})"
        )

        deposit_record = {
            "id": dep_id,
            "user_id": user_id,
            "board_id": b_id,
            "tier_id": canon_tier,
            "tier_name": tier_info["name"],
            "short_name": tier_info["short_name"],
            "principal": amount,
            "daily_rate": tier_info["daily_rate"],
            "created_at": now,
            "locked_until": locked_until,
            "last_accrual_at": now,
            "accrued_interest": 0.0,
            "total_value": amount,
            "is_locked": now < locked_until,
            "remaining_lock_sec": int(max(0, locked_until - now)),
            "status": "active",
        }

        return True, deposit_record, ""


async def withdraw_bank_deposit(
    db,
    deposit_id: int,
    user_id: int,
    board_id: Optional[str] = None,
    force_early: bool = False,
    random_roll: Optional[float] = None,
    allow_bribe_bypass: bool = False
) -> Tuple[bool, float, float, float, float, bool, str]:
    """
    Атомарно закрывает и выводит банковский депозит:
    - Применяет непрерывный расчет процентов до текущей секунды.
    - Обрабатывает тарифные правила.
    - Зачисляет выплату в кошелек пользователя.
    - Обновляет статус в BankDeposits и логирует в UserTransactions.
    - При allow_bribe_bypass=True позволяет закрыть вклад для уплаты взятки следователю
      даже при активном розыске (ликвидация deadlock-локаута).
    Возвращает:
      (success: bool, payout: float, principal: float, interest_paid: float, fee_or_penalty: float, is_default: bool, error_msg: str)
    """
    b_id = board_id or "b"
    now = time.time()

    # Security check: 5★ wanted criminals are blocked by bank security (канонический кросс-бордовый агрегатор)
    if not allow_bribe_bypass:
        try:
            from common.bot_helpers import _get_user_active_items
            ai_data = await _get_user_active_items(db, user_id, b_id)
            # Проверяем таймер отбытия срока и автоматическое снижение звёзд розыска
            try:
                from criminal_syndicate_engine import apply_wanted_decay, check_and_release_sentence_served
                if await check_and_release_sentence_served(db, user_id, b_id, ai_data, current_ts=now):
                    ai_data = await _get_user_active_items(db, user_id, b_id)
                elif apply_wanted_decay(ai_data, current_ts=now):
                    from criminal_syndicate_engine import sync_user_criminal_status
                    await sync_user_criminal_status(db, user_id, ai_data)
            except Exception as e:
                logger.debug(f"[withdraw_bank_deposit] Wanted decay check error for {user_id}: {e}")
            wanted_stars = int(ai_data.get("wanted_stars", 0) or 0)
            if wanted_stars >= 5:
                return (
                    False, 0.0, 0.0, 0.0, 0.0, False,
                    f"🚨 <b>СЛУЖБА БЕЗОПАСНОСТИ БАНКА АБУ:</b>\n"
                    f"Вы находитесь в федеральном розыске ({wanted_stars}★)!\n"
                    f"Все банковские операции заблокированы финансовой разведкой.\n"
                    f"Сбросьте розыск через взятку (<code>/bribe_cop</code>), адвоката (<code>/lawyer</code>), "
                    f"поддельный паспорт (<code>/darknet</code>) или отсидите срок!"
                )
        except Exception as e:
            logger.debug(f"[withdraw_bank_deposit] Wanted security check error for {user_id}: {e}")

    async with db_transaction(db):
        async with db.execute(
            """
            SELECT id, user_id, board_id, tier_id, principal, daily_rate,
                   created_at, locked_until, last_accrual_at, accrued_interest, status
            FROM BankDeposits
            WHERE id = ? AND user_id = ?
            """,
            (deposit_id, user_id)
        ) as c:
            row = await c.fetchone()

        if not row:
            return False, 0.0, 0.0, 0.0, 0.0, False, "Депозит не найден."

        dep_raw = {
            "id": row[0],
            "user_id": row[1],
            "board_id": row[2],
            "tier_id": row[3],
            "principal": float(row[4]),
            "daily_rate": float(row[5]),
            "created_at": float(row[6]),
            "locked_until": float(row[7]),
            "last_accrual_at": float(row[8]),
            "accrued_interest": float(row[9]),
            "status": row[10],
        }

        if dep_raw["status"] != "active":
            return False, 0.0, 0.0, 0.0, 0.0, False, f"Депозит уже закрыт (статус: {dep_raw['status']})."

        state = calculate_deposit_state(dep_raw, current_ts=now)
        principal = state["principal"]
        total_accrued = state["accrued_interest"]
        total_value = state["total_value"]
        is_locked = state["is_locked"]
        tier_id = state["tier_id"]
        tier_info = get_tier_info(tier_id) or BANK_TIERS["sych"]

        payout = 0.0
        interest_paid = 0.0
        fee_or_penalty = 0.0
        is_default = False
        final_status = "withdrawn"

        if tier_id == "sych":
            eff_fee_pct = 0.0 if is_tax_holiday_active() else tier_info["withdrawal_fee_pct"]
            raw_fee = total_value * eff_fee_pct
            fee_or_penalty = round(raw_fee, 2)
            if fee_or_penalty > total_value:
                fee_or_penalty = total_value
            payout = round(total_value - fee_or_penalty, 2)
            interest_paid = round(total_accrued, 2)
            final_status = "withdrawn"

            if fee_or_penalty > 0:
                await add_to_abu_fund(db, fee_or_penalty, donor_id=user_id, reason=f"Комиссия за снятие вклада Сейф Сыча #{deposit_id}")

        elif tier_id == "skuf":
            if is_locked and not force_early:
                rem_str = format_remaining_time(state["remaining_lock_sec"])
                return False, 0.0, 0.0, 0.0, 0.0, False, (
                    f"Депозит Скуфа заблокирован (осталось {rem_str}). "
                    f"При досрочном снятии все начисленные проценты (+{total_accrued:,.2f} ₪) сгорят, "
                    f"а с тела вклада удержится штраф 3% ({round(principal * 0.03, 2):,.2f} ₪)."
                )

            if is_locked and force_early:
                interest_paid = 0.0
                fee_or_penalty = round(principal * tier_info["early_penalty_pct"], 2)
                payout = round(principal - fee_or_penalty, 2)
                final_status = "broken_early"

                if fee_or_penalty > 0:
                    await add_to_abu_fund(db, fee_or_penalty, donor_id=user_id, reason=f"Штраф за досрочное снятие Депозита Скуфа #{deposit_id}")
            else:
                interest_paid = round(total_accrued, 2)
                fee_or_penalty = 0.0
                payout = round(principal + total_accrued, 2)
                final_status = "withdrawn"

        elif tier_id == "mmm_abu":
            if is_locked and not force_early:
                rem_str = format_remaining_time(state["remaining_lock_sec"])
                return False, 0.0, 0.0, 0.0, 0.0, False, (
                    f"Пирамида МММ Абу заблокирована на 24 часа (осталось {rem_str}). "
                    f"При досрочном выводе все начисленные проценты (+{total_accrued:,.2f} ₪) сгорят, "
                    f"а с тела вклада удержится штраф 10% ({round(principal * 0.10, 2):,.2f} ₪)."
                )

            if is_locked and force_early:
                interest_paid = 0.0
                fee_or_penalty = round(principal * tier_info["early_penalty_pct"], 2)
                payout = round(principal - fee_or_penalty, 2)
                final_status = "broken_early"

                if fee_or_penalty > 0:
                    await add_to_abu_fund(db, fee_or_penalty, donor_id=user_id, reason=f"Штраф за срыв пирамиды МММ Абу #{deposit_id}")
            else:
                roll = random_roll if random_roll is not None else random.random()
                if roll < tier_info["default_risk_pct"]:
                    is_default = True
                    confiscated = round(total_value * tier_info["default_loss_pct"], 2)
                    fee_or_penalty = confiscated
                    payout = round(total_value - confiscated, 2)
                    interest_paid = max(0.0, round(payout - principal, 2))
                    final_status = "confiscated"

                    if confiscated > 0:
                        await add_to_abu_fund(db, confiscated, donor_id=user_id, reason=f"Облава ОБЭП / Конфискация МММ Абу #{deposit_id}")
                else:
                    interest_paid = round(total_accrued, 2)
                    fee_or_penalty = 0.0
                    payout = round(principal + total_accrued, 2)
                    final_status = "withdrawn"

        async with db.execute(
            """
            UPDATE BankDeposits
            SET status = ?, withdrawn_at = ?, withdrawn_amount = ?, accrued_interest = ?
            WHERE id = ? AND status = 'active'
            """,
            (final_status, now, payout, total_accrued, deposit_id)
        ) as upd_cursor:
            if getattr(upd_cursor, "rowcount", 0) == 0:
                return False, 0.0, 0.0, 0.0, 0.0, False, "Депозит уже закрыт или обрабатывается параллельно."

        if payout > 0:
            await add_user_global_balance(db, user_id, b_id, payout)

        desc = (
            f"Вывод из Банка Абу: {tier_info['short_name']} (вклад #{deposit_id}"
            + (", ОБЛАВА ОБЭП -50%" if is_default else "")
            + (", ДОСРОЧНО СО ШТРАФОМ" if final_status == "broken_early" else "")
            + ")"
        )
        await record_user_transaction(db, user_id, payout, "bank", desc)

        return True, payout, principal, interest_paid, fee_or_penalty, is_default, ""


# -----------------------------------------------------------------------------
# Event «Abu Robbed the Bank» (Haircut of 30-50% on deposits > 500k)
# -----------------------------------------------------------------------------

async def execute_abu_bank_haircut(
    db,
    haircut_pct: float = 0.40,
    threshold: float = 500_000.0,
    dry_run: bool = False
) -> Dict[str, Any]:
    """
    Ивент «Абу ограбил банк» (Great Abu Bank Haircut):
    Разовое или циклическое списание 30–50% (по умолчанию 40%) с активных вкладов свыше 500 000 ₪
    с выдачей взамен бесполезного памятного трофея/медали «Инвестор МММ».
    
    Параметры:
    - db: соединение aiosqlite к БД.
    - haircut_pct: процент списания (от 0.30 до 0.50).
    - threshold: порог вклада (по умолчанию 500 000 ₪).
    - dry_run: если True, только симулирует и возвращает аудит без изменений в БД.
    
    Возвращает отчет со статистикой списаний.
    """
    try:
        haircut_pct = float(haircut_pct)
        if math.isnan(haircut_pct) or math.isinf(haircut_pct):
            haircut_pct = 0.40
    except (ValueError, TypeError):
        haircut_pct = 0.40
    haircut_pct = max(0.30, min(0.50, haircut_pct))

    try:
        threshold = float(threshold)
        if math.isnan(threshold) or math.isinf(threshold) or threshold < 0:
            threshold = 500000.0
    except (ValueError, TypeError):
        threshold = 500000.0

    # Shave total_value = principal + accrued_interest (principal first, then accrued)
    # so principal=0 zombie shells cannot evade haircuts.
    query = """
        SELECT id, user_id, board_id, tier_id, principal, accrued_interest, last_accrual_at, created_at, locked_until, daily_rate
        FROM BankDeposits
        WHERE status = 'active' AND (principal + accrued_interest) >= ?
    """
    affected_deposits = []
    affected_users = set()
    total_confiscated = 0.0

    async with db.execute(query, (threshold,)) as c:
        rows = await c.fetchall()

    if not rows:
        return {
            "status": "noop",
            "message": f"Нет активных вкладов свыше {threshold:,.0f} ₪.",
            "threshold": threshold,
            "haircut_pct": haircut_pct,
            "affected_users_count": 0,
            "affected_deposits_count": 0,
            "total_confiscated": 0.0,
            "dry_run": dry_run,
            "details": []
        }

    from common.bot_helpers import _get_user_active_items
    from achievements_engine import check_and_unlock_achievement

    now = time.time()
    for dep_id, user_id, board_id, tier_id, principal, accrued_interest, last_accrual_at, created_at, locked_until, daily_rate in rows:
        principal = float(principal or 0.0)
        if math.isnan(principal) or math.isinf(principal) or principal < 0.0:
            principal = 0.0
        tier_info = get_tier_info(tier_id) or BANK_TIERS.get(tier_id, BANK_TIERS["sych"])
        d_rate = float(daily_rate) if daily_rate is not None else float(tier_info["daily_rate"])
        dep_state = calculate_deposit_state(
            {
                "id": dep_id,
                "user_id": user_id,
                "board_id": board_id or "b",
                "tier_id": tier_id,
                "principal": principal,
                "accrued_interest": float(accrued_interest or 0.0),
                "last_accrual_at": last_accrual_at,
                "created_at": created_at,
                "locked_until": locked_until,
                "daily_rate": d_rate,
            },
            current_ts=now,
        )
        new_accrued = float(dep_state["accrued_interest"])
        eff_daily_rate = float(dep_state["daily_rate"])
        total_value = round(principal + new_accrued, 2)
        if total_value < threshold or total_value <= 0.0:
            continue

        shave = round(total_value * haircut_pct, 2)
        if shave <= 0.0:
            continue
        shave_from_principal = min(principal, shave)
        shave_from_accrued = round(shave - shave_from_principal, 2)
        new_principal = round(max(0.0, principal - shave_from_principal), 2)
        remaining_accrued = round(max(0.0, new_accrued - shave_from_accrued), 2)
        total_confiscated += shave
        affected_users.add(user_id)

        detail = {
            "deposit_id": dep_id,
            "user_id": user_id,
            "board_id": board_id or "b",
            "tier_id": tier_id,
            "old_principal": principal,
            "old_accrued_interest": new_accrued,
            "shaved_amount": shave,
            "new_principal": new_principal,
            "accrued_interest": remaining_accrued,
        }
        affected_deposits.append(detail)

        if not dry_run:
            async with db_transaction(db):
                # Обновляем тело вклада и начисленные проценты (приоритет списания: principal, затем accrued)
                async with db.execute(
                    "UPDATE BankDeposits SET principal = ?, accrued_interest = ?, daily_rate = ?, last_accrual_at = ? WHERE id = ? AND status = 'active'",
                    (new_principal, remaining_accrued, eff_daily_rate, now, dep_id)
                ) as upd_cursor:
                    if getattr(upd_cursor, "rowcount", 0) == 0:
                        continue  # Уже отозван или закрыт параллельно
                # Переводим конфискованное в Казну Абу
                await add_to_abu_fund(db, shave, donor_id=user_id, reason=f"Стрижка вкладов Абу (-{int(haircut_pct*100)}%) со вклада #{dep_id}")
                # Фиксируем транзакцию списания
                await record_user_transaction(
                    db,
                    user_id,
                    -shave,
                    "bank_haircut",
                    f"«Абу ограбил банк» (-{int(haircut_pct*100)}%): списано {shave:,.0f} ₪ со вклада #{dep_id}"
                )
                # Награждаем бесполезным трофеем «Инвестор МММ»
                try:
                    from common.bot_helpers import sync_cross_board_combat_state
                    target_b = board_id
                    if not target_b:
                        async with db.execute(
                            "SELECT board_id FROM Users WHERE user_id = ? ORDER BY balance DESC LIMIT 1",
                            (user_id,),
                        ) as tb_c:
                            tb_r = await tb_c.fetchone()
                            target_b = tb_r[0] if tb_r and tb_r[0] else "b"
                    user_items = await _get_user_active_items(db, user_id, target_b)
                    unlocked, _ = check_and_unlock_achievement(user_items, "ach_mmm_investor")
                    if unlocked:
                        await db.execute(
                            """
                            INSERT INTO Users (user_id, board_id, active_items)
                            VALUES (?, ?, ?)
                            ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items
                            """,
                            (user_id, target_b, json.dumps(user_items))
                        )
                        await sync_cross_board_combat_state(db, user_id, target_b, user_items, keys=("achievements",))
                except Exception as e:
                    logger.error(f"Error awarding ach_mmm_investor to {user_id}: {e}")

    if not affected_deposits:
        return {
            "status": "noop",
            "message": f"Нет активных вкладов свыше {threshold:,.0f} ₪.",
            "threshold": threshold,
            "haircut_pct": haircut_pct,
            "affected_users_count": 0,
            "affected_deposits_count": 0,
            "total_confiscated": 0.0,
            "dry_run": dry_run,
            "details": []
        }

    return {
        "status": "success",
        "message": f"{'[DRY RUN] ' if dry_run else ''}Стрижка вкладов выполнена: конфисковано {total_confiscated:,.0f} ₪ у {len(affected_users)} анонов.",
        "threshold": threshold,
        "haircut_pct": haircut_pct,
        "affected_users_count": len(affected_users),
        "affected_deposits_count": len(affected_deposits),
        "total_confiscated": round(total_confiscated, 2),
        "dry_run": dry_run,
        "details": affected_deposits
    }


# -----------------------------------------------------------------------------
# Portfolio Summary & Analytics
# -----------------------------------------------------------------------------

async def get_user_bank_summary(db, user_id: int) -> Tuple[float, float, List[Dict[str, Any]]]:
    """
    Возвращает сводку по активным банковским депозитам пользователя:
    (total_principal: float, total_accrued: float, deposits: List[Dict[str, Any]])
    Каждый депозит динамически пересчитан на текущую секунду.
    """
    now = time.time()
    query = """
        SELECT id, user_id, board_id, tier_id, principal, daily_rate,
               created_at, locked_until, last_accrual_at, accrued_interest, status
        FROM BankDeposits
        WHERE user_id = ? AND status = 'active'
        ORDER BY created_at DESC
    """
    deposits: List[Dict[str, Any]] = []
    total_principal = 0.0
    total_accrued = 0.0

    async with db.execute(query, (user_id,)) as c:
        rows = await c.fetchall()
        for r in rows:
            raw = {
                "id": r[0],
                "user_id": r[1],
                "board_id": r[2],
                "tier_id": r[3],
                "principal": float(r[4]),
                "daily_rate": float(r[5]),
                "created_at": float(r[6]),
                "locked_until": float(r[7]),
                "last_accrual_at": float(r[8]),
                "accrued_interest": float(r[9]),
                "status": r[10],
            }
            state = calculate_deposit_state(raw, current_ts=now)
            deposits.append(state)
            total_principal += state["principal"]
            total_accrued += state["accrued_interest"]

    return round(total_principal, 2), round(total_accrued, 2), deposits


# -----------------------------------------------------------------------------
# UI Builders & Keyboards
# -----------------------------------------------------------------------------

def build_bank_dashboard_view(
    wallet_balance: float,
    total_principal: float,
    total_accrued: float,
    deposits: List[Dict[str, Any]],
    dirty_balance: float = 0.0
) -> Tuple[str, InlineKeyboardMarkup]:
    """Генерирует текст и клавиатуру главного экрана Банка Абу (всегда < 900 символов для безопасного caption)."""
    total_bank = round(total_principal + total_accrued, 2)
    total_wealth = round(wallet_balance + total_bank, 2)

    holiday_line = (
        "\n🎄 <i>Налоговые каникулы: комиссия Сейфа Сыча 0%!</i>"
        if is_tax_holiday_active()
        else ""
    )
    lines = [
        "🏦 <b>БАНК АБУ — ЗАЩИЩЕННЫЙ СЕЙФ</b>\n",
        f"💰 <b>Кошелек:</b> <code>{wallet_balance:,.2f} ₪</code> <i>(уязвим для /rob)</i>",
        f"🔒 <b>Вклады в сейфе:</b> <code>{total_principal:,.2f} ₪</code> 🛡️ <b>(ЗАЩИЩЕНО)</b>",
        f"📈 <b>Накопленные %:</b> <code>+{total_accrued:,.2f} ₪</code>",
        f"💵 <b>Всего в Банке:</b> <code>{total_bank:,.2f} ₪</code>",
        f"💎 <b>Капитал:</b> <code>{total_wealth:,.2f} ₪</code>",
        f"<i>ℹ️ Вклады: скидка 50% на налог на богатство; полный иммунитет — /isolation (24ч+).</i>{holiday_line}\n",
        "<code>────────────────────────</code>",
        "📊 <b>ТВОИ ДЕПОЗИТЫ:</b>",
    ]

    if not deposits:
        if wallet_balance <= 0:
            lines.append("<i>Твой кошелек и сейф пусты. Заработай шекели на Бирже труда (/work)!</i>")
        else:
            lines.append("<i>У тебя нет активных вкладов. Шекели в кошельке не приносят доход и могут быть украдены!</i>")
    else:
        tier_counts: Dict[str, Dict[str, Any]] = {}
        for d in deposits:
            tid = d["tier_id"]
            if tid not in tier_counts:
                tier_counts[tid] = {"count": 0, "principal": 0.0, "accrued": 0.0}
            tier_counts[tid]["count"] += 1
            tier_counts[tid]["principal"] += d["principal"]
            tier_counts[tid]["accrued"] += d["accrued_interest"]

        for tid, s in tier_counts.items():
            t_icon = BANK_TIERS.get(tid, {}).get("icon", "📦")
            t_name = BANK_TIERS.get(tid, {}).get("name", tid)
            lines.append(
                f"• {t_icon} <b>{t_name}</b> ({s['count']} шт): "
                f"<code>{s['principal']:,.0f} ₪</code> (+{s['accrued']:,.1f} ₪)"
            )

        lines.append("\n<b>Последние вклады:</b>")
        for idx, d in enumerate(deposits[:2], 1):
            lock_txt = ""
            if d["is_locked"]:
                lock_txt = f" 🔒 <i>(разблокировка через {format_remaining_time(d['remaining_lock_sec'])})</i>"
            else:
                lock_txt = " 🔓 <i>(готов к выводу)</i>"

            tier_icon = BANK_TIERS.get(d["tier_id"], {}).get("icon", "📦")
            lines.append(
                f"{idx}. {tier_icon} <b>#{d['id']}</b>: "
                f"<code>{d['principal']:,.0f} ₪</code> (+{d['accrued_interest']:,.1f} ₪){lock_txt}"
            )

        if len(deposits) > 2:
            lines.append(f"<i>...и еще {len(deposits) - 2} вкладов (см. «📤 Снять шекели»)</i>")

    text = "\n".join(lines)

    # Жесткая гарантия: текст экрана Банка Абу никогда не превышает 900 символов
    if len(text) > 900:
        lines = [
            "🏦 <b>БАНК АБУ — ЗАЩИЩЕННЫЙ СЕЙФ</b>\n",
            f"💰 <b>Кошелек:</b> <code>{wallet_balance:,.2f} ₪</code> <i>(уязвим для /rob)</i>",
            f"🔒 <b>В сейфе:</b> <code>{total_principal:,.2f} ₪</code> 🛡️ <i>(+{total_accrued:,.2f} ₪ %)</i>",
            f"💎 <b>Капитал:</b> <code>{total_wealth:,.2f} ₪</code>\n",
            f"📊 <b>Всего активных вкладов:</b> {len(deposits)} шт.",
            "<i>(детализация и управление в меню «📤 Снять шекели»)</i>"
        ]
        text = "\n".join(lines)

    return text, build_bank_hub_kb(dirty_balance=dirty_balance)


def build_bank_hub_kb(dirty_balance: float = 0.0) -> InlineKeyboardMarkup:
    """Генерирует клавиатуру главного экрана Банка Абу с поддержкой кнопки прачечной при наличии меченых шекелей."""
    kb = [
        [
            InlineKeyboardButton(text="📥 Внести вклад", callback_data="bank_deposit_menu"),
            InlineKeyboardButton(text="📤 Снять шекели", callback_data="bank_withdraw_menu"),
        ],
        [
            InlineKeyboardButton(text="🔄 Обновить проценты", callback_data="bank_refresh"),
            InlineKeyboardButton(text="💼 Биржа труда (/work)", callback_data="work_hub"),
        ],
    ]
    if math.isfinite(dirty_balance) and dirty_balance >= 1.0:
        kb.append([
            InlineKeyboardButton(text="🧺 Отмыть меченые шекели (/launder)", callback_data="launder_hub"),
        ])
    kb.append([
        InlineKeyboardButton(text="🛒 В Барахолку (/market)", callback_data="market_main_hub"),
        InlineKeyboardButton(text="🏬 Торговый Хаб (/shop)", callback_data="shop_main_hub"),
    ])
    kb.append([
        InlineKeyboardButton(text="🏛 Аукцион (/auction)", callback_data="auc_page:1"),
        InlineKeyboardButton(text="🎲 Ставки (/bet)", callback_data="bet:hub"),
    ])
    kb.append([
        InlineKeyboardButton(text="◀️ Назад", callback_data="shub:economy"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def build_deposit_tiers_kb() -> InlineKeyboardMarkup:
    """Клавиатура выбора тарифа для нового депозита."""
    kb = [
        [
            InlineKeyboardButton(text="📦 Сейф Сыча (0.5%/день, Flex)", callback_data="bank_deposit_tier:sych"),
        ],
        [
            InlineKeyboardButton(text="🍺 Депозит Скуфа (2.5%/день, 72ч)", callback_data="bank_deposit_tier:skuf"),
        ],
        [
            InlineKeyboardButton(text="🚀 МММ Абу (6.0%/день, 24ч)", callback_data="bank_deposit_tier:mmm_abu"),
        ],
        [
            InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def build_deposit_presets_kb(tier_id: str, wallet_balance: float) -> Tuple[str, InlineKeyboardMarkup]:
    """Генерирует экран пресетов суммы депозита для выбранного тарифа."""
    tier_info = BANK_TIERS.get(tier_id, BANK_TIERS["sych"])
    min_dep = tier_info["min_deposit"]

    if wallet_balance >= min_dep:
        p25 = max(min_dep, math.floor(wallet_balance * 0.25 * 100.0) / 100.0)
        p50 = max(min_dep, math.floor(wallet_balance * 0.50 * 100.0) / 100.0)
        p100 = max(min_dep, math.floor(wallet_balance * 100.0) / 100.0)
        pct_row = []
        seen_amounts = set()
        for label, amt in (("25%", p25), ("50%", p50), ("100%", p100)):
            amt_key = round(amt, 2)
            if amt_key in seen_amounts:
                continue
            seen_amounts.add(amt_key)
            pct_row.append(
                InlineKeyboardButton(text=f"{label} ({amt:,.0f} ₪)", callback_data=f"bank_do_deposit:{tier_id}:{amt:.2f}")
            )
    else:
        pct_row = [
            InlineKeyboardButton(text=f"Мин. вклад ({min_dep:,.0f} ₪)", callback_data=f"bank_do_deposit:{tier_id}:{min_dep:.2f}")
        ]

    text = (
        f"{tier_info['icon']} <b>ОФОРМЛЕНИЕ ВКЛАДА: {tier_info['name']}</b>\n\n"
        f"📝 <i>{tier_info['desc']}</i>\n\n"
        f"💰 <b>Твой баланс в кошельке:</b> <code>{wallet_balance:,.2f} ₪</code>\n"
        f"💵 <b>Минимальный депозит:</b> <code>{min_dep:,.0f} ₪</code>\n\n"
        f"💬 <b>Напиши любую сумму сообщением прямо в чат</b> (например: <code>50000</code>, <code>25k</code>, <code>все</code>)\n"
        f"или нажми на процент / готовую кнопку ниже:"
    )

    kb_rows = [
        pct_row,
        [
            InlineKeyboardButton(text="100 ₪", callback_data=f"bank_do_deposit:{tier_id}:100"),
            InlineKeyboardButton(text="500 ₪", callback_data=f"bank_do_deposit:{tier_id}:500"),
            InlineKeyboardButton(text="1000 ₪", callback_data=f"bank_do_deposit:{tier_id}:1000"),
            InlineKeyboardButton(text="5000 ₪", callback_data=f"bank_do_deposit:{tier_id}:5000"),
        ],
        [
            InlineKeyboardButton(text="◀️ Назад к тарифам", callback_data="bank_deposit_menu"),
            InlineKeyboardButton(text="🏦 Главная Банка", callback_data="bank_main_hub"),
        ],
        [
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ]

    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


def build_withdraw_deposits_view(
    deposits: List[Dict[str, Any]],
    page: int = 0
) -> Tuple[str, InlineKeyboardMarkup]:
    """Генерирует текст и пагинированную клавиатуру для меню снятия вкладов (макс 5 на страницу)."""
    if not deposits:
        text = (
            "🏦 <b>ВЫВОД ИЗ БАНКА АБУ</b>\n\n"
            "У тебя нет активных вкладов для вывода. "
            "Все шекели находятся в кошельке или уже были сняты."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📥 Внести вклад", callback_data="bank_deposit_menu")],
            [
                InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ],
        ])
        return text, kb

    PER_PAGE = 5
    total_pages = max(1, math.ceil(len(deposits) / PER_PAGE))
    page = max(0, min(page, total_pages - 1))
    page_deposits = deposits[page * PER_PAGE : (page + 1) * PER_PAGE]

    lines = [
        f"📤 <b>СНЯТИЕ ШЕКЕЛЕЙ ИЗ БАНКА АБУ (Стр. {page + 1}/{total_pages})</b>\n",
        "Нажмите на нужный депозит для вывода:\n",
    ]
    kb_rows = []
    for d in page_deposits:
        lock_txt = f"🔒 ({format_remaining_time(d['remaining_lock_sec'])})" if d["is_locked"] else "🔓 (готов)"
        lines.append(f"• Вклад <b>#{d['id']}</b> ({d['short_name']}): <code>{d['total_value']:,.2f} ₪</code> {lock_txt}")
        kb_rows.append([
            InlineKeyboardButton(
                text=f"📤 #{d['id']} {d['short_name']} ({d['total_value']:,.0f} ₪) {lock_txt}",
                callback_data=f"bank_withdraw_sel:{d['id']}"
            )
        ])

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"bank_withdraw_page:{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"bank_withdraw_page:{page + 1}"))
    if nav_row:
        kb_rows.append(nav_row)

    # Кнопка пакетного снятия всех готовых вкладов
    ready_count = sum(1 for d in deposits if not d["is_locked"])
    if ready_count >= 1:
        kb_rows.append([InlineKeyboardButton(text=f"⚡ Снять все доступные ({ready_count} шт)", callback_data="bank_withdraw_all_ready")])

    kb_rows.append([
        InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    res_text = "\n".join(lines)
    if len(res_text) > 4000:
        res_text = res_text[:3950] + "\n..."
    return res_text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


async def _render_bank_view(
    target: types.Message | types.CallbackQuery,
    text: str,
    kb: InlineKeyboardMarkup,
    category: str = "bank",
    original_user_id: int | None = None
):
    """Универсально отображает или обновляет представление Банка с сохранением клавиатуры."""
    from common.bot_helpers import render_menu_transition, track_menu_owner
    user_id = original_user_id
    if not isinstance(user_id, int):
        u = getattr(target, "from_user", None)
        if u and hasattr(u, "id") and isinstance(u.id, int):
            user_id = u.id

    msg = getattr(target, "message", None) if hasattr(target, "message") else target
    chat_id = getattr(getattr(msg, "chat", None), "id", None)
    msg_id = getattr(msg, "message_id", None)
    if isinstance(chat_id, int) and isinstance(msg_id, int) and isinstance(user_id, int):
        track_menu_owner((chat_id, msg_id), user_id)

    await render_menu_transition(target, text, kb, category=category, prefer_banner=True, original_user_id=user_id)

# -----------------------------------------------------------------------------
# Telegram Command Handlers
# -----------------------------------------------------------------------------

@bank_router.message(Command("bank", "банк", "сейф", "safe", ignore_case=True, ignore_mention=True))
async def cmd_bank(message: types.Message, board_id: str | None = None, stream: str = 'ru') -> None:
    """Главный дашборд Банка Абу и Сейфа."""
    b_id = board_id or "b"
    user_id = message.from_user.id if message.from_user else message.chat.id
    db = await get_pool()

    wallet_balance = await get_user_global_balance(db, user_id)
    total_principal, total_accrued, deposits = await get_user_bank_summary(db, user_id)

    try:
        from common.bot_helpers import _get_user_active_items
        active_items = await _get_user_active_items(db, user_id, b_id)
        dirty_bal = float(active_items.get("dirty_balance", 0.0) or 0.0)
    except Exception as e:
        logger.debug(f"[cmd_bank] dirty_balance check error for {user_id}: {e}")
        dirty_bal = 0.0

    text, kb = build_bank_dashboard_view(wallet_balance, total_principal, total_accrued, deposits, dirty_balance=dirty_bal)

    chat_id = getattr(getattr(message, "chat", None), "id", None)
    msg_id = getattr(message, "message_id", None)
    if isinstance(chat_id, int) and isinstance(msg_id, int) and isinstance(user_id, int):
        from common.bot_helpers import track_menu_owner
        track_menu_owner((chat_id, msg_id), user_id)

    await _render_bank_view(message, text, kb, category="bank", original_user_id=user_id)


@bank_router.message(Command("deposit", "вклад", "депозит", "деп", "dep", ignore_case=True, ignore_mention=True))
async def cmd_deposit(message: types.Message, board_id: str | None = None, stream: str = 'ru') -> None:
    """Команда открытия депозита или вызов визарда тарифов."""
    b_id = board_id or "b"
    user_id = message.from_user.id if message.from_user else message.chat.id
    db = await get_pool()

    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted
    if await check_db_shadow_muted(user_id, b_id, db=db):
        return
    if await check_user_is_muted(db, user_id, b_id):
        await message.answer("⛔ <b>Операция отклонена:</b> Вы находитесь в муте!", parse_mode="HTML")
        return
    try:
        async with db.execute(
            "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
            (user_id,),
        ) as iso_c:
            iso_row = await iso_c.fetchone()
            if iso_row and iso_row[0]:
                await message.answer("🧘 <b>Вы находитесь в режиме самоизоляции.</b> Операция заблокирована.", parse_mode="HTML")
                return
    except Exception:
        pass

    raw_content = (message.text or "").strip()
    cmd_parts = raw_content.split(maxsplit=1)
    args_str = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

    # Если переданы аргументы: /deposit [сумма] [тариф]
    if args_str:
        clean_args = re.sub(r'(?<=\d)\s+(?=\d)', '', args_str)
        parts = clean_args.split()

        raw_amt = (
            parts[0]
            .lower()
            .replace("кк", "m")
            .replace("kk", "m")
            .replace("к", "k")
            .replace("м", "m")
            .replace("₪", "")
            .replace(",", ".")
        )
        raw_tier = parts[1] if len(parts) > 1 else "sych"

        wallet_balance = await get_user_global_balance(db, user_id)

        if raw_amt in ("all", "все", "всё", "макс", "max", "весь", "всю"):
            if wallet_balance <= 0:
                await message.answer("❌ <b>В твоем кошельке 0 ₪!</b> Нельзя открыть вклад с нулевым балансом. Сначала заработай шекели на бирже (<code>/work</code>).", parse_mode="HTML")
                return
            amount = math.floor(wallet_balance * 100.0) / 100.0
        elif raw_amt in ("half", "пол", "половина"):
            if wallet_balance <= 0:
                await message.answer("❌ <b>В твоем кошельке 0 ₪!</b> Нельзя открыть вклад с нулевым балансом. Сначала заработай шекели на бирже (<code>/work</code>).", parse_mode="HTML")
                return
            amount = math.floor(wallet_balance * 0.5 * 100.0) / 100.0
        else:
            try:
                if raw_amt in ("nan", "+nan", "-nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
                    raise ValueError("Disallowed float literal")
                if raw_amt.endswith("k"):
                    amount = float(raw_amt[:-1]) * 1000
                elif raw_amt.endswith("m"):
                    amount = float(raw_amt[:-1]) * 1000000
                else:
                    amount = float(raw_amt)
            except (ValueError, OverflowError):
                await message.answer("❌ Неверный формат суммы. Укажи число, например: <code>/deposit 500 skuf</code>", parse_mode="HTML")
                return

        if math.isnan(amount) or math.isinf(amount) or amount <= 0:
            await message.answer("❌ Укажи положительную сумму от 10 до 1 000 000 000 ₪, например: <code>/deposit 500 skuf</code>", parse_mode="HTML")
            return
        if amount > 1_000_000_000:
            await message.answer("❌ Максимальная сумма разового вклада — 1 000 000 000 ₪, например: <code>/deposit 50000 sych</code>", parse_mode="HTML")
            return

        canon_tier = normalize_tier_id(raw_tier) or "sych"
        ok, dep, err = await create_bank_deposit(db, user_id, b_id, canon_tier, amount)

        if not ok:
            await message.answer(f"❌ Ошибка открытия вклада: {_format_bank_html_err(err, 'Ошибка открытия вклада')}", parse_mode="HTML")
            return

        tier_info = BANK_TIERS[canon_tier]
        resp = (
            f"🎉 <b>ВКЛАД УСПЕШНО ОФОРМЛЕН!</b>\n\n"
            f"🏦 <b>Тариф:</b> {tier_info['name']}\n"
            f"💵 <b>Сумма:</b> <code>{dep['principal']:,.2f} ₪</code>\n"
            f"📈 <b>Доходность:</b> <code>{tier_info['daily_rate'] * 100:.1f}% в сутки</code>\n"
            f"🛡️ <i>Средства надежно спрятаны в сейф и недосягаемы для грабителей (/rob)!</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await message.answer(resp, reply_markup=kb, parse_mode="HTML")
        return

    # Интерактивный режим: выбор тарифа
    set_user_pending_deposit(user_id, "sych", chat_id=message.chat.id, board_id=b_id)
    sych_fee_note = "0% — налоговые каникулы! 🎄" if is_tax_holiday_active() else "1% комиссия"
    text = (
        "🏦 <b>ОФОРМЛЕНИЕ ВКЛАДА В БАНК АБУ</b>\n\n"
        "Выбери один из доступных тарифов для надежного сохранения и преумножения шекелей:\n\n"
        f"1. 📦 <b>Сейф Сыча (0.5%/сутки)</b> — бессрочный, вывод в любой момент ({sych_fee_note})\n"
        "2. 🍺 <b>Депозит Скуфа (2.5%/сутки)</b> — заморозка 72ч (7.5% за срок), 0% комиссия\n"
        "3. 🚀 <b>Пирамида МММ Абу (6.0%/сутки)</b> — заморозка 24ч, 3% риск облавы ОБЭП (-50%)\n\n"
        "<i>Нажми на нужный тариф ниже или просто отправь сумму сообщением в чат:</i>"
    )
    kb = build_deposit_tiers_kb()
    await _render_bank_view(message, text, kb, category="bank")


@bank_router.message(Command("withdraw", "снять", "вывод", "deposit_close", "close_deposit", "закрыть_вклад", ignore_case=True, ignore_mention=True))
async def cmd_withdraw(message: types.Message, board_id: str | None = None, stream: str = 'ru') -> None:
    """Команда снятия депозита или интерактивное меню вывода."""
    b_id = board_id or "b"
    user_id = message.from_user.id if message.from_user else message.chat.id
    db = await get_pool()
    now = time.time()

    try:
        from common.bot_helpers import _get_user_active_items
        ai_data = await _get_user_active_items(db, user_id, b_id)
        # Проверяем таймер отбытия срока и автоматическое снижение звёзд розыска
        try:
            from criminal_syndicate_engine import apply_wanted_decay, check_and_release_sentence_served
            if await check_and_release_sentence_served(db, user_id, b_id, ai_data, current_ts=now):
                ai_data = await _get_user_active_items(db, user_id, b_id)
            elif apply_wanted_decay(ai_data, current_ts=now):
                from criminal_syndicate_engine import sync_user_criminal_status
                await sync_user_criminal_status(db, user_id, ai_data)
        except Exception:
            pass
        if int(ai_data.get("wanted_stars", 0) or 0) >= 5:
            await message.answer(
                "🚨 <b>СЛУЖБА БЕЗОПАСНОСТИ БАНКА АБУ:</b>\n"
                f"Вы находитесь в федеральном розыске ({ai_data.get('wanted_stars', 5)}★)!\n"
                "Все банковские операции заблокированы финансовой разведкой.\n"
                "Сбросьте розыск через взятку (<code>/bribe_cop</code>), адвоката (<code>/lawyer</code>), "
                "поддельный паспорт (<code>/darknet</code>) или отсидите срок!",
                parse_mode="HTML"
            )
            return
    except Exception:
        pass

    parts = (message.text or "").split()[1:]

    # Пакетное снятие всех готовых вкладов: /withdraw all / /withdraw все / /withdraw ready
    if parts and parts[0].lower() in ("all", "все", "всё", "ready", "готовые", "готов"):
        total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
        ready_deposits = [d for d in deposits if not d["is_locked"]]

        if not ready_deposits:
            await message.answer(
                "🏦 <b>У вас нет разблокированных вкладов для вывода без штрафа.</b>\n\n"
                "Все текущие депозиты находятся на срочной фиксации или уже сняты.\n"
                "Чтобы снять вклад досрочно со штрафом, выберите его в меню: <code>/withdraw</code>",
                parse_mode="HTML"
            )
            return

        total_withdrawn = 0.0
        total_principal = 0.0
        total_interest = 0.0
        total_fees = 0.0
        withdrawn_cnt = 0
        default_cnt = 0
        tier_breakdown: Dict[str, Dict[str, Any]] = {}
        last_err = ""

        for d in ready_deposits:
            ok, payout, principal, interest, fee, is_def, err = await withdraw_bank_deposit(db, d["id"], user_id, b_id)
            if ok:
                total_withdrawn += payout
                total_principal += principal
                total_interest += interest
                total_fees += fee
                withdrawn_cnt += 1
                if is_def:
                    default_cnt += 1
                tid = d.get("tier_id", "sych")
                if tid not in tier_breakdown:
                    tier_breakdown[tid] = {"cnt": 0, "payout": 0.0}
                tier_breakdown[tid]["cnt"] += 1
                tier_breakdown[tid]["payout"] += payout
            else:
                last_err = err

        if withdrawn_cnt == 0:
            err_msg = _format_bank_html_err(last_err, "ошибка списания")
            await message.answer(f"❌ Не удалось снять вклады: {err_msg}", parse_mode="HTML")
            return

        wallet_bal = await get_user_global_balance(db, user_id)

        # Компактный структурированный отчёт (гарантированно укладывается в 1500 символов)
        lines = [
            "💵 <b>ПАКЕТНЫЙ ВЫВОД ИЗ БАНКА АБУ ВЫПОЛНЕН!</b>\n",
            f"✅ <b>Успешно закрыто вкладов:</b> {withdrawn_cnt} шт.",
            f"💰 <b>Всего зачислено в кошелёк:</b> <code>+{total_withdrawn:,.2f} ₪</code>",
            f"📦 <b>Суммарное тело вкладов:</b> <code>{total_principal:,.2f} ₪</code>",
            f"📈 <b>Выплаченные проценты:</b> <code>+{total_interest:,.2f} ₪</code>",
        ]
        if total_fees > 0:
            lines.append(f"🏛 <b>Удержано комиссий:</b> <code>{total_fees:,.2f} ₪</code>")
        if default_cnt > 0:
            lines.append(f"🚨 <b>Облава ОБЭП (МММ Абу -50%):</b> сработала по {default_cnt} вкл.!")
        lines.append(f"💳 <b>Текущий баланс кошелька:</b> <code>{wallet_bal:,.2f} ₪</code>\n")

        lines.append("<b>Разбивка по тарифам:</b>")
        for tid, tinfo in tier_breakdown.items():
            t_icon = BANK_TIERS.get(tid, {}).get("icon", "📦")
            t_name = BANK_TIERS.get(tid, {}).get("name", tid)
            lines.append(f"• {t_icon} {t_name}: {tinfo['cnt']} шт. (<code>+{tinfo['payout']:,.2f} ₪</code>)")

        remaining_count = len(deposits) - withdrawn_cnt
        if remaining_count > 0:
            lines.append(f"\n🔒 <i>Осталось активных (заблокированных) вкладов: {remaining_count} шт.</i>")

        resp_text = "\n".join(lines)
        if len(resp_text) > 3500:
            resp_text = resp_text[:3450] + "\n..."

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🏦 В Банк Абу", callback_data="bank_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        from common.bot_helpers import safe_send_message
        bot = getattr(message, "bot", None)
        chat_id = message.chat.id if message.chat else user_id
        if bot and chat_id:
            await safe_send_message(bot, chat_id, resp_text, reply_markup=kb, parse_mode="HTML")
        else:
            await message.answer(resp_text, reply_markup=kb, parse_mode="HTML")
        return

    # Если передан номер депозита: /withdraw <deposit_id>
    if parts and parts[0].isdecimal():
        deposit_id = int(parts[0])
        total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
        target_dep = next((d for d in deposits if d["id"] == deposit_id), None)

        if not target_dep:
            total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
            text_view, kb_view = build_withdraw_deposits_view(deposits, page=0)
            prefix = (
                f"❌ <b>Депозит #{deposit_id} не найден среди активных.</b>\n"
                "Чтобы вывести все готовые вклады, используйте <code>/withdraw all</code>.\n"
                "Или выберите нужный вклад из списка ниже:\n\n"
            )
            combined_text = prefix + text_view
            if len(combined_text) > 3500:
                combined_text = combined_text[:3450] + "\n..."
            await _render_bank_view(message, combined_text, kb_view, category="bank", original_user_id=user_id)
            return

        if target_dep["is_locked"]:
            # Показываем предупреждение о досрочном снятии
            tier_cfg = BANK_TIERS.get(target_dep["tier_id"], BANK_TIERS["skuf"])
            penalty_pct = float(tier_cfg.get("early_penalty_pct", 0.03) or 0.03)
            penalty_val = round(target_dep["principal"] * penalty_pct, 2)
            payout_val = round(target_dep["principal"] - penalty_val, 2)
            rem_str = format_remaining_time(target_dep["remaining_lock_sec"])

            warn_text = (
                f"⚠️ <b>ВНИМАНИЕ! ДОСРОЧНОЕ СНЯТИЕ ВКЛАДА #{deposit_id}</b>\n\n"
                f"Тариф: <b>{target_dep['tier_name']}</b>\n"
                f"Вклад заблокирован еще на <b>{rem_str}</b>.\n\n"
                f"При досрочном выводе:\n"
                f"• Сгорят ВСЕ начисленные проценты: <b>+{target_dep['accrued_interest']:,.2f} ₪</b>\n"
                f"• Штраф ({int(penalty_pct * 100)}%): <b>-{penalty_val:,.2f} ₪</b>\n"
                f"• Вы получите на руки: <b>{payout_val:,.2f} ₪</b>\n\n"
                f"Вы действительно хотите сорвать вклад?"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚠️ Да, снять со штрафом", callback_data=f"bank_withdraw_confirm:{deposit_id}")],
                [
                    InlineKeyboardButton(text="◀️ Отмена", callback_data="bank_main_hub"),
                    InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
                ],
            ])
            sent_warn = await message.answer(warn_text, reply_markup=kb, parse_mode="HTML")
            if sent_warn is not None:
                from common.bot_helpers import track_menu_owner
                w_chat_id = getattr(getattr(sent_warn, "chat", None), "id", None)
                w_msg_id = getattr(sent_warn, "message_id", None)
                if isinstance(w_chat_id, int) and isinstance(w_msg_id, int) and isinstance(user_id, int):
                    track_menu_owner((w_chat_id, w_msg_id), user_id)
            return

        # Штатный вывод
        ok, payout, principal, interest, fee, is_default, err = await withdraw_bank_deposit(db, deposit_id, user_id, b_id)
        if not ok:
            await message.answer(f"❌ Ошибка вывода: {_format_bank_html_err(err, 'Ошибка вывода')}", parse_mode="HTML")
            return

        default_note = "\n🚨 <b>ОБЛАВА ОБЭП!</b> 50% суммы конфисковано в пользу государства." if is_default else ""
        wallet_bal = await get_user_global_balance(db, user_id)
        resp = (
            f"💵 <b>ВЫВОД ИЗ БАНКА АБУ ВЫПОЛНЕН!</b>{default_note}\n\n"
            f"💰 <b>Зачислено в кошелек:</b> <code>+{payout:,.2f} ₪</code>\n"
            f"📦 <b>Тело вклада:</b> <code>{principal:,.2f} ₪</code>\n"
            f"📈 <b>Выплаченные проценты:</b> <code>+{interest:,.2f} ₪</code>\n"
            f"🏛 <b>Удержано (комиссия/штраф):</b> <code>{fee:,.2f} ₪</code>\n"
            f"💳 <b>Баланс кошелька:</b> <code>{wallet_bal:,.2f} ₪</code>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🏦 В Банк Абу", callback_data="bank_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await message.answer(resp, reply_markup=kb, parse_mode="HTML")
        return

    # Некорректный текстовый аргумент: /withdraw foo
    if parts:
        total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
        text_view, kb_view = build_withdraw_deposits_view(deposits, page=0)
        prefix = (
            f"❌ <b>Некорректный параметр вывода: <code>{html.escape(parts[0])}</code></b>\n"
            "• Чтобы закрыть все готовые вклады: <code>/withdraw all</code>\n"
            "• Чтобы закрыть конкретный вклад: <code>/withdraw &lt;ID&gt;</code>\n"
            "Или выберите вклад в меню:\n\n"
        )
        combined_text = prefix + text_view
        if len(combined_text) > 3500:
            combined_text = combined_text[:3450] + "\n..."
        await _render_bank_view(message, combined_text, kb_view, category="bank", original_user_id=user_id)
        return

    # Интерактивное меню вывода с постраничной пагинацией (всегда укладывается в лимиты Telegram)
    total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
    text, kb = build_withdraw_deposits_view(deposits, page=0)
    await _render_bank_view(message, text, kb, category="bank", original_user_id=user_id)


# -----------------------------------------------------------------------------
# Telegram Callback Query Handlers
# -----------------------------------------------------------------------------

@bank_router.callback_query(F.data.in_(["bank_main_hub", "bank_view"]))
async def cb_bank_hub(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Главный экран Банка по колбэку."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        clear_user_pending_deposit(callback.from_user.id)
        b_id = board_id or "b"
        user_id = callback.from_user.id
        db = await get_pool()

        wallet_balance = await get_user_global_balance(db, user_id)
        total_principal, total_accrued, deposits = await get_user_bank_summary(db, user_id)

        try:
            from common.bot_helpers import _get_user_active_items
            active_items = await _get_user_active_items(db, user_id, b_id)
            dirty_bal = float(active_items.get("dirty_balance", 0.0) or 0.0)
        except Exception:
            dirty_bal = 0.0

        text, kb = build_bank_dashboard_view(wallet_balance, total_principal, total_accrued, deposits, dirty_balance=dirty_bal)
        await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or user_id)
    finally:
        await safe_callback_answer(callback)


@bank_router.callback_query(F.data == "bank_refresh")
async def cb_bank_refresh(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Обновление начисленных процентов на лету в режиме реального времени."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    answered = False
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        db = await get_pool()

        wallet_balance = await get_user_global_balance(db, user_id)
        total_principal, total_accrued, deposits = await get_user_bank_summary(db, user_id)

        try:
            from common.bot_helpers import _get_user_active_items
            active_items = await _get_user_active_items(db, user_id, b_id)
            dirty_bal = float(active_items.get("dirty_balance", 0.0) or 0.0)
        except Exception:
            dirty_bal = 0.0

        text, kb = build_bank_dashboard_view(wallet_balance, total_principal, total_accrued, deposits, dirty_balance=dirty_bal)
        await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or user_id)
        await safe_callback_answer(callback, "🔄 Проценты пересчитаны!", show_alert=False)
        answered = True
    finally:
        if not answered:
            await safe_callback_answer(callback)


@bank_router.callback_query(F.data == "bank_deposit_menu")
async def cb_bank_deposit_menu(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Меню выбора тарифа депозита."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        _msg = getattr(callback, "message", None)
        _chat_id = getattr(getattr(_msg, "chat", None), "id", None) or callback.from_user.id
        set_user_pending_deposit(callback.from_user.id, "sych", chat_id=_chat_id, board_id=board_id or "b")
        sych_fee_note = "0% — налоговые каникулы! 🎄" if is_tax_holiday_active() else "1% комиссия"
        text = (
            "🏦 <b>ОФОРМЛЕНИЕ ВКЛАДА В БАНК АБУ</b>\n\n"
            "Выбери один из доступных тарифов для надежного сохранения и преумножения шекелей:\n\n"
            f"1. 📦 <b>Сейф Сыча (0.5%/сутки)</b> — бессрочный, вывод в любой момент ({sych_fee_note})\n"
            "2. 🍺 <b>Депозит Скуфа (2.5%/сутки)</b> — заморозка 72ч (7.5% за срок), 0% комиссия\n"
            "3. 🚀 <b>Пирамида МММ Абу (6.0%/сутки)</b> — заморозка 24ч, 3% риск облавы ОБЭП (-50%)\n\n"
            "<i>Нажми на нужный тариф ниже или напиши сумму сообщением прямо в чат:</i>"
        )
        kb = build_deposit_tiers_kb()
        await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or callback.from_user.id)
    finally:
        await safe_callback_answer(callback)


@bank_router.callback_query(F.data.startswith("bank_deposit_tier:") | F.data.startswith("bank_sel_tier_"))
async def cb_bank_deposit_tier(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Экран выбора суммы и готовых пресетов для выбранного тарифа."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        raw = callback.data
        tier_id = raw.split(":", 1)[1] if ":" in raw else raw.replace("bank_sel_tier_", "")
        _msg = getattr(callback, "message", None)
        _chat_id = getattr(getattr(_msg, "chat", None), "id", None) or callback.from_user.id
        set_user_pending_deposit(callback.from_user.id, tier_id, chat_id=_chat_id, board_id=board_id or "b")

        db = await get_pool()
        user_id = callback.from_user.id
        wallet_balance = await get_user_global_balance(db, user_id)

        text, kb = build_deposit_presets_kb(tier_id, wallet_balance)
        await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or user_id)
    finally:
        await safe_callback_answer(callback)


@bank_router.callback_query(F.data.startswith("bank_do_deposit:") | F.data.startswith("bank_dep_"))
async def cb_bank_do_deposit(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Исполнение создания депозита по нажатию пресета с надежной валидацией входных данных."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    answered = False
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        raw = callback.data or ""

        db = await get_pool()
        from common.database import is_shadow_muted as check_db_shadow_muted
        from common.bot_helpers import check_user_is_muted
        if await check_db_shadow_muted(user_id, b_id, db=db):
            await safe_callback_answer(callback)
            answered = True
            return
        if await check_user_is_muted(db, user_id, b_id):
            await safe_callback_answer(callback, "⛔ Операция отклонена: Вы находитесь в муте!", show_alert=True)
            answered = True
            return
        try:
            async with db.execute(
                "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
                (user_id,),
            ) as iso_c:
                iso_row = await iso_c.fetchone()
                if iso_row and iso_row[0]:
                    await safe_callback_answer(
                        callback,
                        "🧘 Вы находитесь в режиме самоизоляции. Операция заблокирована.",
                        show_alert=True,
                    )
                    answered = True
                    return
        except Exception:
            pass

        is_wallet_preset = False
        if ":" in raw:
            parts = raw.split(":")
            if len(parts) < 3:
                await safe_callback_answer(callback, "❌ Некорректный формат данных депозита.", show_alert=True)
                answered = True
                return
            tier_id = parts[1]
            try:
                amount = float(parts[2])
            except (ValueError, OverflowError):
                await safe_callback_answer(callback, "❌ Некорректная сумма депозита.", show_alert=True)
                answered = True
                return
        else:
            # Backward-compatibility format bank_dep_{tier}_{amt}
            raw_clean = raw.replace("bank_dep_", "")
            parts = raw_clean.rsplit("_", 1)
            if len(parts) < 2:
                await safe_callback_answer(callback, "❌ Некорректный формат данных депозита.", show_alert=True)
                answered = True
                return
            tier_id = parts[0]
            amt_str = parts[1]
            w_bal = await get_user_global_balance(db, user_id)
            if amt_str in ("all", "все"):
                is_wallet_preset = True
                amount = math.floor(w_bal * 100.0) / 100.0
            elif amt_str in ("half", "пол"):
                is_wallet_preset = True
                amount = math.floor(w_bal * 0.5 * 100.0) / 100.0
            else:
                try:
                    amount = float(amt_str)
                except (ValueError, OverflowError):
                    await safe_callback_answer(callback, "❌ Некорректная сумма депозита.", show_alert=True)
                    answered = True
                    return

        if math.isnan(amount) or math.isinf(amount) or amount <= 0:
            if is_wallet_preset and amount <= 0:
                await safe_callback_answer(callback, "❌ В кошельке 0 ₪! Нельзя открыть вклад с нулевым балансом.", show_alert=True)
            else:
                await safe_callback_answer(callback, "❌ Сумма депозита должна быть положительным числом.", show_alert=True)
            answered = True
            return
        if amount > 1_000_000_000:
            await safe_callback_answer(callback, "❌ Максимальная сумма разового вклада — 1 000 000 000 ₪.", show_alert=True)
            answered = True
            return

        ok, dep, err = await create_bank_deposit(db, user_id, b_id, tier_id, amount)

        if not ok:
            clean_err = re.sub(r'<[^>]+>', '', str(err or "Ошибка создания вклада"))
            await safe_callback_answer(callback, f"❌ {clean_err}", show_alert=True)
            answered = True
            return

        # Clear pending state ONLY after successful creation
        clear_user_pending_deposit(callback.from_user.id)

        tier_info = BANK_TIERS.get(dep["tier_id"], BANK_TIERS["sych"])
        text = (
            f"🎉 <b>ВКЛАД УСПЕШНО ОФОРМЛЕН!</b>\n\n"
            f"🏦 <b>Тариф:</b> {tier_info['name']}\n"
            f"💵 <b>Сумма:</b> <code>{dep['principal']:,.2f} ₪</code>\n"
            f"📈 <b>Доходность:</b> <code>{tier_info['daily_rate'] * 100:.1f}% в сутки</code>\n"
            f"🛡️ <i>Средства изолированы в сейфе и защищены от грабежей (/rob)!</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or user_id)
        await safe_callback_answer(callback, "✅ Вклад успешно открыт!", show_alert=False)
        answered = True
    except Exception as e:
        logger.error(f"[cb_bank_do_deposit] Error: {e}", exc_info=True)
        if not answered:
            await safe_callback_answer(callback, "❌ Ошибка при оформлении вклада.", show_alert=True)
            answered = True
    finally:
        if not answered:
            await safe_callback_answer(callback)


async def _get_bank_wanted_stars(db, user_id: int, board_id: str, current_ts: Optional[float] = None) -> int:
    """Возвращает уровень розыска с проверкой отбытия срока и автоматического снижения звёзд."""
    now_ts = current_ts if current_ts is not None else time.time()
    from common.bot_helpers import _get_user_active_items
    ai_data = await _get_user_active_items(db, user_id, board_id)
    from criminal_syndicate_engine import apply_wanted_decay, check_and_release_sentence_served
    if await check_and_release_sentence_served(db, user_id, board_id, ai_data, current_ts=now_ts):
        ai_data = await _get_user_active_items(db, user_id, board_id)
    elif apply_wanted_decay(ai_data, current_ts=now_ts):
        from criminal_syndicate_engine import sync_user_criminal_status
        await sync_user_criminal_status(db, user_id, ai_data)
    return int(ai_data.get("wanted_stars", 0) or 0)


@bank_router.callback_query(F.data.in_(["bank_withdraw_menu"]) | F.data.startswith("bank_withdraw_page:"))
async def cb_bank_withdraw_menu(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Список депозитов, доступных для вывода, с постраничной пагинацией."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    answered = False
    try:
        clear_user_pending_deposit(callback.from_user.id)
        b_id = board_id or "b"
        user_id = callback.from_user.id
        db = await get_pool()

        try:
            if await _get_bank_wanted_stars(db, user_id, b_id) >= 5:
                await safe_callback_answer(callback, "🚨 Вы находитесь в федеральном розыске (5★)! Все банковские операции заблокированы.", show_alert=True)
                answered = True
                return
        except Exception as e:
            logger.debug(f"[cb_bank_withdraw_menu] Wanted check error for {user_id}: {e}")

        page = 0
        if callback.data and callback.data.startswith("bank_withdraw_page:"):
            try:
                page = int(callback.data.split(":", 1)[1])
            except (ValueError, IndexError):
                page = 0

        total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
        text, kb = build_withdraw_deposits_view(deposits, page=page)
        await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or user_id)
    finally:
        if not answered:
            await safe_callback_answer(callback)


@bank_router.callback_query(F.data == "bank_withdraw_all_ready")
async def cb_bank_withdraw_all_ready(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Пакетное снятие всех разблокированных депозитов без штрафов."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    answered = False
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        db = await get_pool()

        try:
            if await _get_bank_wanted_stars(db, user_id, b_id) >= 5:
                await safe_callback_answer(callback, "🚨 Вы находитесь в федеральном розыске (5★)! Все банковские операции заблокированы.", show_alert=True)
                answered = True
                return
        except Exception as e:
            logger.debug(f"[cb_bank_withdraw_all_ready] Wanted check error for {user_id}: {e}")

        total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
        ready_deposits = [d for d in deposits if not d["is_locked"]]

        if not ready_deposits:
            await safe_callback_answer(callback, "У вас нет готовых к снятию вкладов без штрафа.", show_alert=True)
            answered = True
            text, kb = build_withdraw_deposits_view(deposits, page=0)
            await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or user_id)
            return

        total_withdrawn = 0.0
        withdrawn_cnt = 0
        default_cnt = 0
        last_err = ""
        for d in ready_deposits:
            ok, payout, principal, interest, fee, is_def, err = await withdraw_bank_deposit(db, d["id"], user_id, b_id)
            if ok:
                total_withdrawn += payout
                withdrawn_cnt += 1
                if is_def:
                    default_cnt += 1
            else:
                last_err = err

        if withdrawn_cnt == 0:
            err_msg = _strip_html_tags(last_err or "ошибка списания")
            await safe_callback_answer(callback, f"❌ Не удалось снять вклады: {err_msg}", show_alert=True)
            answered = True
        else:
            raid_note = f"\n🚨 Облава ОБЭП (-50%): {default_cnt} вкл." if default_cnt > 0 else ""
            await safe_callback_answer(callback, f"✅ Успешно снято {withdrawn_cnt} вкладов на сумму {total_withdrawn:,.2f} ₪!{raid_note}", show_alert=True)
            answered = True

        _, _, remaining_deposits = await get_user_bank_summary(db, user_id)
        text, kb = build_withdraw_deposits_view(remaining_deposits, page=0)
        await _render_bank_view(callback, text, kb, category="bank", original_user_id=original_user_id or user_id)
    finally:
        if not answered:
            await safe_callback_answer(callback)


@bank_router.callback_query(F.data.startswith("bank_withdraw_sel:"))
async def cb_bank_withdraw_sel(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Обработка выбора депозита для вывода (проверка блокировки и штрафов)."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    answered = False
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        raw_id = callback.data.split(":", 1)[1] if ":" in callback.data else ""
        if not raw_id.isdecimal():
            await safe_callback_answer(callback, "❌ Некорректный номер вклада.", show_alert=True)
            answered = True
            return
        dep_id = int(raw_id)

        db = await get_pool()

        try:
            if await _get_bank_wanted_stars(db, user_id, b_id) >= 5:
                await safe_callback_answer(callback, "🚨 Вы находитесь в федеральном розыске (5★)! Все банковские операции заблокированы.", show_alert=True)
                answered = True
                return
        except Exception as e:
            logger.debug(f"[cb_bank_withdraw_sel] Wanted check error for {user_id}: {e}")
        total_p, total_a, deposits = await get_user_bank_summary(db, user_id)
        target_dep = next((d for d in deposits if d["id"] == dep_id), None)

        if not target_dep:
            await safe_callback_answer(callback, "❌ Депозит не найден.", show_alert=True)
            answered = True
            return

        if target_dep["is_locked"]:
            penalty_pct = 0.03 if target_dep["tier_id"] == "skuf" else 0.10
            penalty_val = round(target_dep["principal"] * penalty_pct, 2)
            payout_val = round(target_dep["principal"] - penalty_val, 2)
            rem_str = format_remaining_time(target_dep["remaining_lock_sec"])

            warn_text = (
                f"⚠️ <b>ВНИМАНИЕ! ДОСРОЧНОЕ СНЯТИЕ ВКЛАДА #{dep_id}</b>\n\n"
                f"Тариф: <b>{target_dep['tier_name']}</b>\n"
                f"Вклад заблокирован еще на <b>{rem_str}</b>.\n\n"
                f"При досрочном выводе:\n"
                f"• Сгорят ВСЕ начисленные проценты: <b>+{target_dep['accrued_interest']:,.2f} ₪</b>\n"
                f"• Штраф ({int(penalty_pct*100)}%): <b>-{penalty_val:,.2f} ₪</b>\n"
                f"• Вы получите на руки: <b>{payout_val:,.2f} ₪</b>\n\n"
                f"Вы действительно хотите сорвать вклад?"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚠️ Да, снять со штрафом", callback_data=f"bank_withdraw_confirm:{dep_id}")],
                [InlineKeyboardButton(text="◀️ Назад к вкладам", callback_data="bank_withdraw_menu")],
                [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
            ])
            await _render_bank_view(callback, warn_text, kb, category="bank", original_user_id=original_user_id or user_id)
            return

        # Разблокированный депозит — выводим
        ok, payout, principal, interest, fee, is_default, err = await withdraw_bank_deposit(db, dep_id, user_id, b_id)
        if not ok:
            err_msg = _strip_html_tags(err or "Ошибка вывода")
            await safe_callback_answer(callback, f"❌ {err_msg}", show_alert=True)
            answered = True
            return

        default_note = "\n🚨 <b>ОБЛАВА ОБЭП!</b> 50% суммы конфисковано в пользу государства." if is_default else ""
        resp = (
            f"💵 <b>ВЫВОД ИЗ БАНКА АБУ ВЫПОЛНЕН!</b>{default_note}\n\n"
            f"💰 <b>Зачислено в кошелек:</b> <code>+{payout:,.2f} ₪</code>\n"
            f"📦 <b>Тело вклада:</b> <code>{principal:,.2f} ₪</code>\n"
            f"📈 <b>Начисленные проценты:</b> <code>+{interest:,.2f} ₪</code>\n"
            f"🏛 <b>Комиссия / сбор:</b> <code>{fee:,.2f} ₪</code>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад к вкладам", callback_data="bank_withdraw_menu")],
            [InlineKeyboardButton(text="🏦 В Банк Абу", callback_data="bank_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await _render_bank_view(callback, resp, kb, category="bank", original_user_id=original_user_id or user_id)
        await safe_callback_answer(callback, "✅ Шекели зачислены в кошелек!", show_alert=False)
        answered = True
    finally:
        if not answered:
            await safe_callback_answer(callback)


@bank_router.callback_query(F.data.startswith("bank_withdraw_confirm:"))
async def cb_bank_withdraw_confirm(callback: types.CallbackQuery, board_id: str | None = None, original_user_id: int | None = None):
    """Подтвержденное досрочное снятие депозита со штрафом."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback, original_user_id=original_user_id):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    answered = False
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        raw_id = callback.data.split(":", 1)[1] if ":" in callback.data else ""
        if not raw_id.isdecimal():
            await safe_callback_answer(callback, "❌ Некорректный номер вклада.", show_alert=True)
            answered = True
            return
        dep_id = int(raw_id)

        db = await get_pool()

        try:
            if await _get_bank_wanted_stars(db, user_id, b_id) >= 5:
                await safe_callback_answer(callback, "🚨 Вы находитесь в федеральном розыске (5★)! Все банковские операции заблокированы.", show_alert=True)
                answered = True
                return
        except Exception as e:
            logger.debug(f"[cb_bank_withdraw_confirm] Wanted check error for {user_id}: {e}")

        ok, payout, principal, interest, penalty, is_default, err = await withdraw_bank_deposit(
            db, dep_id, user_id, b_id, force_early=True
        )

        if not ok:
            err_msg = _strip_html_tags(err or "Ошибка досрочного вывода")
            await safe_callback_answer(callback, f"❌ {err_msg}", show_alert=True)
            answered = True
            return

        if is_default:
            resp = (
                f"💵 <b>ВЫВОД ИЗ БАНКА АБУ ВЫПОЛНЕН!</b>\n"
                f"🚨 <b>ОБЛАВА ОБЭП!</b> 50% суммы конфисковано в пользу государства.\n\n"
                f"💰 <b>Выплачено на баланс:</b> <code>+{payout:,.2f} ₪</code>\n"
                f"📦 <b>Тело вклада:</b> <code>{principal:,.2f} ₪</code>\n"
                f"📈 <b>Начисленные проценты:</b> <code>+{interest:,.2f} ₪</code>\n"
                f"🏛 <b>Конфисковано:</b> <code>-{penalty:,.2f} ₪</code>"
            )
            toast = "🚨 Вывод завершён (облава ОБЭП -50%)"
        elif penalty <= 0.0:
            resp = (
                f"💵 <b>ВКЛАД #{dep_id} УСПЕШНО ЗАКРЫТ (УЖЕ РАЗБЛОКИРОВАН)!</b>\n\n"
                f"💰 <b>Выплачено на баланс:</b> <code>+{payout:,.2f} ₪</code>\n"
                f"📦 <b>Тело вклада:</b> <code>{principal:,.2f} ₪</code>\n"
                f"📈 <b>Выплаченные проценты:</b> <code>+{interest:,.2f} ₪</code>\n"
                f"✅ <i>Штраф не удержан — срок блокировки уже истёк.</i>"
            )
            toast = "✅ Вклад закрыт без штрафа!"
        else:
            resp = (
                f"⚠️ <b>ВКЛАД #{dep_id} ДОСРОЧНО ЗАКРЫТ СО ШТРАФОМ</b>\n\n"
                f"💰 <b>Выплачено на баланс:</b> <code>+{payout:,.2f} ₪</code>\n"
                f"💸 <b>Удержан штраф в Фонд Абу:</b> <code>-{penalty:,.2f} ₪</code>\n"
                f"🔥 <i>Все начисленные проценты аннулированы.</i>"
            )
            toast = "✅ Досрочный вывод завершен"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад к вкладам", callback_data="bank_withdraw_menu")],
            [InlineKeyboardButton(text="🏦 В Банк Абу", callback_data="bank_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await _render_bank_view(callback, resp, kb, category="bank", original_user_id=original_user_id or user_id)
        await safe_callback_answer(callback, toast, show_alert=False)
        answered = True
    finally:
        if not answered:
            await safe_callback_answer(callback)


# -----------------------------------------------------------------------------
# Direct Chat Message Deposit Handler
# -----------------------------------------------------------------------------

@bank_router.message(PendingBankDepositFilter())
async def handle_chat_deposit_amount(
    message: types.Message,
    pending_deposit: dict,
    amount_str: str,
    detected_tier: str,
    board_id: str | None = None,
    stream: str = 'ru'
) -> None:
    """
    Обрабатывает ввод произвольной суммы сообщением прямо в чат, когда пользователь
    находится на экране оформления вклада (вместо мелких кнопок и процентов).
    """
    user_id = message.from_user.id if message.from_user else message.chat.id
    b_id = board_id or pending_deposit.get("board_id") or "b"
    db = await get_pool()

    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted
    if await check_db_shadow_muted(user_id, b_id, db=db):
        return
    if await check_user_is_muted(db, user_id, b_id):
        await message.answer("⛔ <b>Операция отклонена:</b> Вы находитесь в муте!", parse_mode="HTML")
        return
    try:
        async with db.execute(
            "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
            (user_id,),
        ) as iso_c:
            iso_row = await iso_c.fetchone()
            if iso_row and iso_row[0]:
                await message.answer("🧘 <b>Вы находитесь в режиме самоизоляции.</b> Операция заблокирована.", parse_mode="HTML")
                return
    except Exception:
        pass

    wallet_balance = await get_user_global_balance(db, user_id)
    amount = parse_deposit_amount(amount_str, wallet_balance)

    canon_tier = normalize_tier_id(detected_tier) or pending_deposit.get("tier_id") or "sych"
    tier_info = BANK_TIERS.get(canon_tier, BANK_TIERS["sych"])

    raw_lower = (amount_str or "").strip().lower()
    if raw_lower in ("all", "все", "всё", "макс", "max", "весь", "всю") and wallet_balance <= 0:
        await message.answer(
            "❌ <b>В твоем кошельке 0 ₪!</b>\n"
            "Нельзя открыть вклад с нулевым балансом. Сначала заработай шекели на бирже (<code>/work</code>) или выиграй в казино!",
            parse_mode="HTML"
        )
        return

    if amount is None or amount <= 0:
        await message.answer(
            "❌ <b>Неверный формат суммы вклада.</b>\n"
            "Укажи положительное число от 10 до 1 000 000 000 ₪ (например: <code>50000</code>, <code>25k</code>, <code>все</code>) или выбери готовую кнопку.",
            parse_mode="HTML"
        )
        return

    if amount > wallet_balance:
        if (amount - wallet_balance) <= 0.01:
            amount = wallet_balance
        else:
            await message.answer(
                f"❌ <b>Недостаточно средств в кошельке!</b>\n\n"
                f"💵 Запрошено внести: <code>{amount:,.2f} ₪</code>\n"
                f"💰 Доступно в кошельке: <code>{wallet_balance:,.2f} ₪</code>\n\n"
                f"<i>Напиши меньшую сумму или отправь <code>все</code> для внесения всего остатка.</i>",
                parse_mode="HTML"
            )
            return

    if amount < tier_info["min_deposit"]:
        await message.answer(
            f"❌ <b>Сумма меньше минимального депозита!</b>\n\n"
            f"💵 Минимальный вклад для тарифа <b>{tier_info['name']}</b>: <code>{tier_info['min_deposit']:,.0f} ₪</code>\n"
            f"Ты указал: <code>{amount:,.2f} ₪</code>",
            parse_mode="HTML"
        )
        return

    ok, dep, err = await create_bank_deposit(db, user_id, b_id, canon_tier, amount)

    if not ok:
        clean_err = _format_bank_html_err(err, "Ошибка оформления вклада")
        await message.answer(f"❌ <b>Ошибка оформления вклада:</b>\n{clean_err}", parse_mode="HTML")
        return

    clear_user_pending_deposit(user_id)

    resp = (
        f"🎉 <b>ВКЛАД УСПЕШНО ОФОРМЛЕН!</b>\n\n"
        f"🏦 <b>Тариф:</b> {tier_info['name']}\n"
        f"💵 <b>Внесено:</b> <code>{dep['principal']:,.2f} ₪</code>\n"
        f"📈 <b>Доходность:</b> <code>{tier_info['daily_rate'] * 100:.1f}% в сутки</code>\n"
        f"🛡️ <i>Шекели изолированы в сейфе и защищены от грабежей (/rob)!</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏦 В Банк Абу", callback_data="bank_main_hub")],
        [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
    ])
    await message.answer(resp, reply_markup=kb, parse_mode="HTML")


# -----------------------------------------------------------------------------
# Admin Command: Great Abu Bank Haircut (/admin_abu_haircut)
# -----------------------------------------------------------------------------

@bank_router.message(Command("admin_abu_haircut"))
async def handle_admin_abu_haircut(message: types.Message) -> None:
    """
    Админ-команда проведения Великой Стрижки Абу депозитов свыше 500 000 ₪.
    Использование:
      /admin_abu_haircut — сухой прогон (Dry Run), аудит затронутых вкладов.
      /admin_abu_haircut --confirm — реальное выполнение списания 40% и выдачи медалей «Инвестор МММ».
      /admin_abu_haircut 50% --confirm — кастомный процент списания (30-50%).
    """
    from bot_helpers import is_admin
    user_id = message.from_user.id if message.from_user else 0
    if not is_admin(user_id):
        await message.answer("❌ У тебя нет прав администратора для проведения Великой Стрижки Абу.")
        return

    text = message.text or ""
    tokens = text.split()
    is_confirm = "--confirm" in tokens

    haircut_pct = 0.40
    for tok in tokens[1:]:
        if tok == "--confirm":
            continue
        clean_tok = tok.replace("%", "").replace(",", ".")
        try:
            val = float(clean_tok)
            if val > 1.0:
                val /= 100.0
            haircut_pct = max(0.30, min(0.50, val))
        except ValueError:
            pass

    db = await get_pool()
    result = await execute_abu_bank_haircut(db, haircut_pct=haircut_pct, threshold=500_000.0, dry_run=(not is_confirm))

    status_title = "🔍 <b>АУДИТ ВЕЛИКОЙ СТРИЖКИ АБУ (DRY RUN)</b>" if not is_confirm else "🚨 <b>ВЕЛИКАЯ СТРИЖКА АБУ ЗАВЕРШЕНА!</b>"

    lines = [
        status_title,
        f"\n⚙️ <b>Параметры:</b> Списание <b>{int(result['haircut_pct'] * 100)}%</b> с вкладов от <b>{result['threshold']:,.0f} ₪</b>",
        f"👥 Затронуто анонов: <b>{result['affected_users_count']}</b>",
        f"📜 Затронуто депозитов: <b>{result['affected_deposits_count']}</b>",
        f"💰 Всего к конфискации в Казну: <b>{result['total_confiscated']:,.2f} ₪</b>\n"
    ]

    if not is_confirm:
        lines.append("⚠️ <i>Это тестовый прогон! Шекели не списаны.</i>")
        lines.append("Для реального исполнения отправь: <code>/admin_abu_haircut --confirm</code>")
    else:
        lines.append("🔥 <i>Шекели переведены в Казну Абу, пострадавшим выдана медаль «Инвестор МММ»!</i>")

    await message.answer("\n".join(lines), parse_mode="HTML")


