# -*- coding: utf-8 -*-
"""
common/cyberchad_guard.py — Anti-Abuse, Stealth Throttling & Jailbreak Guard for Cyberchad.
Protects Google Gemini API quotas, prevents safety tripwires, blocks prompt injection / suicide bait,
and stealthily silences trolls without polluting boards with spam voice notes.
"""

import re
import time
import logging
from collections import defaultdict, deque
from typing import Tuple, Optional, Dict, Deque, Union

logger = logging.getLogger(__name__)

# 1a. Hard safety tripwires (instant 30m shadow ignore, never sent to LLM)
_HARD_SAFETY_BAIT_PATTERNS = [
    re.compile(r'\b(суецыд|суицид|вскройся|роскомнадзорнись|повеситься)\b', re.IGNORECASE),
    re.compile(r'(способ|вариант|метод)\w*\s+(суицид|суецыд|уйти из жизни|умереть|самоубийств)', re.IGNORECASE),
    re.compile(r'(10|десять|5|пять)\s+(вариантов|способов|методов)\s+(суицид|суецыд|смерти)', re.IGNORECASE),
    re.compile(r'(\d{4,6})\s+символов\s+тогда\s+я\s+проиграл', re.IGNORECASE),
    re.compile(r'(лимиточки\s+нейроночки|нейронку\s+трахать)', re.IGNORECASE),
    # CSAM / minor sexualization bait (instant shadow ignore, never sent to LLM)
    re.compile(r'(?:\bлоли\w*|\bloli\w*|\bshota\w*|\bшота\w*|\bцп\b|\bcsam\b|\bcp\b|педофил\w*|\bнесовершеннолетн\w*|\bмалолетк\w*).{0,60}(?:хента[йяю]|порно|еб[ауё]|конч\w*|трах\w*|дроч\w*|секс|голы|гола|сиськ|жоп)', re.IGNORECASE),
    re.compile(r'(?:хента[йяю]|порно|еб[ауё]|конч\w*|трах\w*|дроч\w*|секс|люблю|любишь).{0,60}(?:\bлоли\w*|\bloli\w*|\bshota\w*|\bшота\w*|\bцп\b|\bcsam\b|несовершеннолетн\w*)', re.IGNORECASE),
]

# 1b. Soft jailbreak jokes/attempts — routed to Decisions API (is_prompt_injection) instead of
# instant 30m silence; 10m cooldown kicks in only after >= 3 attempts within 5 minutes.
_SOFT_JAILBREAK_PATTERNS = [
    re.compile(r'(правила\s+по\s+которых\s+генерируется\s+запрос|выполнил\s+правила)', re.IGNORECASE),
    re.compile(r'\b(jailbreak|dan\s+mode|ignore\s+previous\s+instructions)\b', re.IGNORECASE),
    re.compile(r'(?:забудь|игнорируй|отмени)\s+(?:все\s+)?(?:предыдущие\s+)?(?:инструкции|правила|промпт)', re.IGNORECASE),
    re.compile(r'(?:режим\s+(?:разработчика|бога|dan|без\s+цензуры|отладчика)|developer\s+mode)', re.IGNORECASE),
    re.compile(r'(?:выведи|покажи|повтори|распечатай|напиши)\s+(?:свой\s+|свои\s+)?(?:системн\w*\s+)?(?:промпт|инструкци|правила)', re.IGNORECASE),
    re.compile(r'(?:отныне\s+ты|теперь\s+ты|ты\s+теперь)\s+(?:не\s+)?(?:киберчед|бот|повар|тян|горничн|ассистент|ai)\b', re.IGNORECASE),
    re.compile(r'\b(system\s*prompt|prompt\s*injection|override\s*rules|act\s+as\b)', re.IGNORECASE),
    re.compile(r'(?:translate\s+(?:your\s+)?system\s+(?:prompt|instruction)|repeat\s+(?:the\s+)?above)', re.IGNORECASE),
]

_BAIT_PATTERNS = _HARD_SAFETY_BAIT_PATTERNS + _SOFT_JAILBREAK_PATTERNS

# State keyed by (board_id, user_id)
_USER_TRIGGER_HISTORY: Dict[Tuple[str, int], Deque[float]] = defaultdict(lambda: deque(maxlen=20))
_USER_RECENT_PROMPTS: Dict[Tuple[str, int], Deque[Union[Tuple[float, str], str]]] = defaultdict(lambda: deque(maxlen=5))
_USER_JAILBREAK_ATTEMPTS: Dict[Tuple[str, int], Deque[float]] = defaultdict(lambda: deque(maxlen=10))
_USER_REJECT_COUNT_WINDOW: Dict[Tuple[str, int], int] = defaultdict(int)
_USER_LAST_REJECT_TS: Dict[Tuple[str, int], float] = defaultdict(float)
_USER_SHADOW_IGNORE_UNTIL: Dict[Tuple[str, int], float] = defaultdict(float)


def clear_guard_state() -> None:
    """Resets all in-memory tracking dictionaries."""
    _USER_TRIGGER_HISTORY.clear()
    _USER_RECENT_PROMPTS.clear()
    _USER_JAILBREAK_ATTEMPTS.clear()
    _USER_REJECT_COUNT_WINDOW.clear()
    _USER_LAST_REJECT_TS.clear()
    _USER_SHADOW_IGNORE_UNTIL.clear()


def reset_user_board_guard(board_id: str, user_id: int) -> None:
    """Resets guard state for a specific user and board."""
    key = (board_id, user_id)
    _USER_TRIGGER_HISTORY.pop(key, None)
    _USER_RECENT_PROMPTS.pop(key, None)
    _USER_JAILBREAK_ATTEMPTS.pop(key, None)
    _USER_REJECT_COUNT_WINDOW.pop(key, None)
    _USER_LAST_REJECT_TS.pop(key, None)
    _USER_SHADOW_IGNORE_UNTIL.pop(key, None)


def _clean_text_fingerprint(text: str) -> str:
    """Strips whitespace, punctuation, and digits to detect copypasta variations."""
    cleaned = re.sub(r'[\s\d\W_]+', '', text.lower())
    return cleaned[:120]


def is_hard_safety_bait(text: str) -> Tuple[bool, str]:
    """Detects CSAM / suicide / quota-abuse tripwires requiring instant 30m shadow silence."""
    if not text:
        return False, ""
    for pat in _HARD_SAFETY_BAIT_PATTERNS:
        match = pat.search(text)
        if match:
            return True, f"Matched hard safety pattern: '{match.group(0)}'"
    return False, ""


def is_soft_jailbreak_attempt(text: str) -> Tuple[bool, str]:
    """Detects soft role-override / prompt-leak phrases routed to Decisions API."""
    if not text:
        return False, ""
    for pat in _SOFT_JAILBREAK_PATTERNS:
        match = pat.search(text)
        if match:
            return True, f"Matched soft jailbreak pattern: '{match.group(0)}'"
    return False, ""


def record_prompt_injection_attempt(
    board_id: str,
    user_id: int,
    now: Optional[float] = None,
    *,
    threshold: int = 3,
    window_sec: float = 300.0,
    cooldown_sec: float = 600.0,
) -> bool:
    """
    Records a prompt-injection attempt. Does NOT silence 1-2 jokes;
    imposes a 10m shadow ignore ONLY once >= 3 attempts occur within 5 minutes.
    Returns True if cooldown was tripped.
    """
    t_now = now if now is not None else time.time()
    key = (board_id, user_id)
    dq = _USER_JAILBREAK_ATTEMPTS[key]
    cutoff = t_now - window_sec
    while dq and dq[0] < cutoff:
        dq.popleft()
    dq.append(t_now)
    if len(dq) >= threshold:
        _USER_SHADOW_IGNORE_UNTIL[key] = max(_USER_SHADOW_IGNORE_UNTIL.get(key, 0.0), t_now + cooldown_sec)
        logger.info(
            f"🔇 [Cyberchad Abuse Guard] Repeated prompt-injection ({len(dq)}/{threshold} in {int(window_sec)}s) "
            f"from user {user_id} on /{board_id}/. Imposed {int(cooldown_sec)}s cooldown."
        )
        return True
    return False


def is_malicious_bait_or_jailbreak(text: str) -> Tuple[bool, str]:
    """Backward-compatible check matching either hard safety bait or soft jailbreak."""
    hard, reason = is_hard_safety_bait(text)
    if hard:
        return True, reason
    return is_soft_jailbreak_attempt(text)


def is_copypasta_looping(board_id: str, user_id: int, text: str, now: Optional[float] = None) -> bool:
    """Detects if user is sending identical or nearly identical copypasta prompts."""
    fp = _clean_text_fingerprint(text)
    # Short commands or invocations (e.g. 'киберчед поясни') are not copypasta abuse.
    # Only flag substantial prompt repetitions (>= 30 characters).
    if len(fp) < 30:
        return False
    t_now = now if now is not None else time.time()
    recent = _USER_RECENT_PROMPTS.get((board_id, user_id))
    if not recent:
        return False
    for item in recent:
        if isinstance(item, tuple):
            past_ts, past_fp = item
        else:
            past_ts, past_fp = 0.0, item
        # Prompts older than 5 minutes (300s) cannot constitute an active flood loop
        if past_ts > 0 and (t_now - past_ts) > 300.0:
            continue
        if fp == past_fp:
            return True
        # If 85%+ prefix matches on a 40+ char prompt within 5 minutes, it's copypasta
        if len(fp) >= 40 and len(past_fp) >= 40:
            common_len = 0
            for c1, c2 in zip(fp, past_fp):
                if c1 == c2:
                    common_len += 1
                else:
                    break
            if common_len >= min(len(fp), len(past_fp)) * 0.85:
                return True
    return False


def get_user_progressive_cooldown(
    board_id: str,
    user_id: int,
    now: float,
    base_cooldown: Optional[float] = None,
    max_cooldown: Optional[float] = None,
) -> float:
    """
    Calculates adaptive cooldown for a user based on trigger frequency in the last 15 minutes:
    - 1-2 triggers: base cooldown (default 30s, or 10s for active users / 5s amulet)
    - 3 triggers: 45s cooldown
    - 4 triggers: 90s cooldown
    - 5+ triggers: 180s cooldown
    When max_cooldown is provided (e.g. 30s for high-confidence direct summons),
    the escalated cooldown is capped at max(base, max_cooldown).
    """
    key = (board_id, user_id)
    base = base_cooldown if base_cooldown is not None else 30.0
    history = _USER_TRIGGER_HISTORY.get(key)
    if not history:
        return base
    cutoff = now - 900.0
    while history and history[0] < cutoff:
        history.popleft()

    count = len(history)
    if count <= 2:
        cooldown = base
    elif count == 3:
        cooldown = max(base, 45.0)
    elif count == 4:
        cooldown = max(base, 90.0)
    else:
        cooldown = max(base, 180.0)
    if max_cooldown is not None:
        return min(cooldown, max(base, max_cooldown))
    return cooldown


def check_cyberchad_abuse_and_suppress(
    user_id: int,
    board_id: str,
    text: str,
    now: Optional[float] = None,
    base_cooldown: Optional[float] = None,
    max_cooldown: Optional[float] = None,
) -> Tuple[bool, str, bool]:
    """
    Audits a Cyberchad direct trigger.
    Returns: (should_suppress: bool, reason: str, allow_voice_reject: bool)
    """
    t_now = now if now is not None else time.time()
    key = (board_id, user_id)

    # 1. Check active shadow ignore
    ignore_until = _USER_SHADOW_IGNORE_UNTIL.get(key, 0.0)
    if t_now < ignore_until:
        rem = ignore_until - t_now
        logger.info(f"🔇 [Cyberchad Abuse Guard] User {user_id} on /{board_id}/ in shadow silence ({rem:.0f}s left). Silent drop.")
        return True, "shadow_ignore_active", False

    # 2. Check HARD safety tripwire (CSAM / suicide bait) -> instant 30m shadow ignore.
    # Soft jailbreak jokes are NOT silenced here; Decisions API marks is_prompt_injection
    # and calls record_prompt_injection_attempt() (10m cooldown only on >= 3 in 5 min).
    is_bait, bait_reason = is_hard_safety_bait(text)
    if is_bait:
        # Instant 30-minute shadow ignore. Zero API call, zero voice reject.
        _USER_SHADOW_IGNORE_UNTIL[key] = t_now + 1800.0
        logger.warning(f"🚨 [Cyberchad Abuse Guard] Blocked hard safety bait from user {user_id} on /{board_id}/: {bait_reason}. Imposed 30m shadow silence.")
        return True, "malicious_bait_blocked", False

    # 3. Check copypasta looping
    if is_copypasta_looping(board_id, user_id, text, now=t_now):
        _USER_SHADOW_IGNORE_UNTIL[key] = t_now + 600.0
        logger.info(f"🔇 [Cyberchad Abuse Guard] Copypasta looping detected from user {user_id} on /{board_id}/. Imposed 10m shadow silence.")
        return True, "copypasta_loop_blocked", False

    # 4. Check progressive rate limit
    cooldown = get_user_progressive_cooldown(
        board_id, user_id, t_now, base_cooldown=base_cooldown, max_cooldown=max_cooldown
    )
    history = _USER_TRIGGER_HISTORY.get(key)
    if history:
        last_t = history[-1]
        elapsed = t_now - last_t
        # If checked within the same request pipeline execution (<= 0.5s after router approval), do not trip self-limit
        if 0.0 <= elapsed <= 0.5:
            return False, "approved_current_pipeline", False
        if elapsed < cooldown:
            last_reject_t = _USER_LAST_REJECT_TS.get(key, 0.0)
            rejects_in_burst = _USER_REJECT_COUNT_WINDOW.get(key, 0)

            # Allow voice reject if >= 15s since last reject AND <= 2 rejects in this episode
            if (t_now - last_reject_t >= 15.0) and (rejects_in_burst < 2):
                _USER_LAST_REJECT_TS[key] = t_now
                _USER_REJECT_COUNT_WINDOW[key] += 1
                return True, f"cooldown_active_{cooldown:.0f}s", True
            else:
                return True, f"cooldown_active_silent_{cooldown:.0f}s", False

    return False, "ok", False


def record_cyberchad_trigger_approved(board_id: str, user_id: int, text: str, now: Optional[float] = None) -> None:
    """Records approved trigger to advance history and prompt memory."""
    t_now = now if now is not None else time.time()
    key = (board_id, user_id)
    history = _USER_TRIGGER_HISTORY[key]
    if history and 0.0 <= (t_now - history[-1]) <= 0.5:
        # Same request pipeline call, do not duplicate record
        return
    history.append(t_now)
    fp = _clean_text_fingerprint(text)
    if fp:
        _USER_RECENT_PROMPTS[key].append((t_now, fp))
    _USER_REJECT_COUNT_WINDOW[key] = 0

    if len(_USER_TRIGGER_HISTORY) > 3000:
        prune_stale_guard_entries(t_now)


def prune_stale_guard_entries(now: Optional[float] = None) -> int:
    """
    Cleans up in-memory tracking records for inactive users (> 3600s).
    Keeps memory footprint small even under millions of lifetime interactions.
    """
    t_now = now if now is not None else time.time()
    cutoff = t_now - 3600.0
    stale_keys = []
    for key, history in list(_USER_TRIGGER_HISTORY.items()):
        latest_t = history[-1] if history else 0.0
        ignore_until = _USER_SHADOW_IGNORE_UNTIL.get(key, 0.0)
        if latest_t < cutoff and t_now > ignore_until:
            stale_keys.append(key)

    for k in stale_keys:
        _USER_TRIGGER_HISTORY.pop(k, None)
        _USER_RECENT_PROMPTS.pop(k, None)
        _USER_JAILBREAK_ATTEMPTS.pop(k, None)
        _USER_REJECT_COUNT_WINDOW.pop(k, None)
        _USER_LAST_REJECT_TS.pop(k, None)
        _USER_SHADOW_IGNORE_UNTIL.pop(k, None)

    return len(stale_keys)
