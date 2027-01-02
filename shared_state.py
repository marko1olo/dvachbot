from common.config import *
from concurrent.futures import ThreadPoolExecutor
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup
import os
import re
import asyncio
import random
import weakref
from collections import defaultdict, deque, OrderedDict
from dataclasses import dataclass
from typing import Dict, Any, Optional, Union
from common.db_pool import LazyLock


RE_REPLY_QUOTE = re.compile(r'(Пост №|Post No\.)(<[^>]+>)*(\s*<[^>]+>)*(\d+)')
RE_REPLY_QUOTE_FORMAT = re.compile(r'(Пост №|Post No\.)(<[^>]+>)*(\s*<[^>]+>)*(\d+)')
RE_MULTI_REPLY = re.compile(r'(?:>>|&gt;&gt;)(\d+)')
RE_MULTI_REPLY_LOCAL = re.compile(r'(?:>>|&gt;&gt;)(\d+)')


from common.board_config import BOARD_CONFIG
import time
import logging
from datetime import datetime, timedelta, timezone

def adjust_delay_for_msk_night(delay_sec: float, now_ts: float | None = None) -> float:
    """Pushes a background timer wakeup past MSK quiet hours (00:00-08:59 UTC+3)."""
    ts = time.time() if now_ts is None else float(now_ts)
    wake_msk = datetime.fromtimestamp(ts + delay_sec, tz=timezone.utc) + timedelta(hours=3)
    if 0 <= wake_msk.hour < 9:
        morning_msk = wake_msk.replace(hour=9, minute=0, second=0, microsecond=0)
        extra = (morning_msk - wake_msk).total_seconds()
        if extra > 0:
            return delay_sec + extra
    return delay_sec


def normalize_storage_timestamp(val) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=timezone.utc)
        return val.timestamp()
    if isinstance(val, str):
        try:
            return float(val)
        except ValueError:
            try:
                dt = datetime.fromisoformat(val)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                return 0.0
    return 0.0

BOARDS = list(BOARD_CONFIG.keys())
message_queues = {board: asyncio.Queue(maxsize=0) for board in BOARDS}
runtime_logger = logging.getLogger('runtime')

POSITIVE_REACTIONS = {'👍', '❤', '🔥', '❤‍🔥', '😍', '👌', '💯', '🙏', '🎉', '❤️', '♥️', '🥰', '🤩'}
LAUGHING_REACTIONS = {'😂', '🤣', '😁', '😄', '😆'}
NEGATIVE_REACTIONS = {'👎', '💩', '🤮', '🤢', '😡', '🤬', '🖕'}
CLOWN_REACTION = {'🤡'}
THINKING_REACTIONS = {'🤔', '🧐', '🤨'}
SHOCK_REACTIONS = {'🤯', '😱', '😮', '😯', '😲'}
SAD_REACTIONS = {'😢', '😭', '💔'}
POLITICAL_REACTIONS = {'🇷🇺', '🇺🇦'}
SYMBOLIC_REACTIONS = {'🏴‍☠️', '♂️'}
INSULT_REACTIONS = {'🐓', '🐖'}
MAT_WORDS = ["сука", "блядь", "пиздец", "ебать", "нах", "пизда", "хуйня", "ебал", "блять", "отъебись", "ебаный", "еблан", "ХУЙ", "ПИЗДА", "хуйло", "долбаёб", "пидорас"]

BEST_CHANNEL_ID = int(os.getenv("BEST_CHANNEL_ID", -1002827087363))
LIKES_THRESHOLD = 4
AUTHOR_NOTIFY_LIMIT_PER_MINUTE = 2
ENABLE_MULTILANG = False
QUICK_QUOTE_POST_DISTANCE = 300
PRIORITY_DELIVERY_ENABLED = BOT_PRIORITY_DELIVERY
DELIVERY_INITIAL_CHUNK_SIZE = BOT_DELIVERY_INITIAL_CHUNK_SIZE
DELIVERY_MAX_CHUNK_SIZE = BOT_DELIVERY_MAX_CHUNK_SIZE
DELIVERY_MIN_CHUNK_SIZE = BOT_DELIVERY_MIN_CHUNK_SIZE
DELIVERY_PER_RECIPIENT_TIMEOUT_SEC = BOT_DELIVERY_PER_RECIPIENT_TIMEOUT_SEC
DELIVERY_PHASE_GUARD_SEC = BOT_DELIVERY_PHASE_GUARD_SEC
DELIVERY_MAX_RECIPIENT_RETRIES = BOT_DELIVERY_MAX_RECIPIENT_RETRIES
DELIVERY_SLOW_PHASE_SEC = BOT_DELIVERY_SLOW_PHASE_SEC
DELIVERY_TELEGRAM_REQUEST_TIMEOUT_SEC = float(os.getenv("BOT_DELIVERY_TELEGRAM_REQUEST_TIMEOUT_SEC", "15.0"))
DURABLE_DELIVERY_QUEUE_ENABLED = BOT_DURABLE_DELIVERY_QUEUE
MAX_COPY_MAP_POSTS_IN_MEMORY = BOT_COPY_CACHE_POST_LIMIT
MAX_MESSAGES_IN_MEMORY = BOT_POST_CACHE_LIMIT
PRIORITY_PHASE_BUDGET_SEC = BOT_PRIORITY_PHASE_BUDGET_SEC
PASSIVE_PHASE_BUDGET_SEC = BOT_PASSIVE_PHASE_BUDGET_SEC

class BoundedDict(OrderedDict):
    """
    Ordered dictionary with a strict maximum capacity.
    Operates as an LRU / FIFO bounded cache:
    - __setitem__: sets key, moves to end (most recent). If len > max_size, evicts oldest in O(1).
    - update(): updates keys, trims excess.
    - setdefault(): sets default if key missing, moves to end, trims excess.
    """
    def __init__(self, *args, max_size: int = 20000, maxsize: int | None = None, **kwargs):
        if maxsize is not None:
            max_size = maxsize
        elif args and isinstance(args[0], int) and len(args) == 1 and not kwargs:
            max_size = args[0]
            args = ()
        self.max_size = max(1, int(max_size))
        self.maxsize = self.max_size
        super().__init__(*args, **kwargs)
        self._enforce_limit()

    def __setitem__(self, key: Any, value: Any):
        super().__setitem__(key, value)
        super().move_to_end(key)
        self._enforce_limit()

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self._enforce_limit()

    def setdefault(self, key: Any, default: Any = None) -> Any:
        val = super().setdefault(key, default)
        super().move_to_end(key)
        self._enforce_limit()
        return val

    def _enforce_limit(self):
        while len(self) > self.max_size:
            self.popitem(last=False)

    def copy(self):
        return BoundedDict(self, max_size=self.max_size)

    def __repr__(self):
        return f"BoundedDict(max_size={self.max_size}, {super().__repr__()})"


class BoundedDefaultDict(BoundedDict):
    """
    Ordered defaultdict with strict maximum capacity.
    Behaves like collections.defaultdict (auto-creates missing keys on __getitem__)
    while evicting the oldest entries in O(1) once max_size is exceeded.
    """
    def __init__(self, default_factory=None, *args, max_size: int = 10000, maxsize: int | None = None, **kwargs):
        if default_factory is not None and not callable(default_factory):
            raise TypeError("first argument must be callable or None")
        self.default_factory = default_factory
        super().__init__(*args, max_size=max_size, maxsize=maxsize, **kwargs)

    def __missing__(self, key: Any) -> Any:
        if self.default_factory is None:
            raise KeyError(key)
        val = self.default_factory()
        self[key] = val
        return val

    def copy(self):
        return BoundedDefaultDict(self.default_factory, self, max_size=self.max_size)

    def __repr__(self):
        return f"BoundedDefaultDict({self.default_factory!r}, max_size={self.max_size}, {OrderedDict.__repr__(self)})"


author_reaction_notify_lock = LazyLock()
author_reaction_notify_tracker = BoundedDefaultDict(list, max_size=10000)
pending_edit_lock = LazyLock()
pending_edit_tasks = {}
current_media_groups = {}
media_group_creation_lock = LazyLock()
media_group_timers = {}
sent_media_groups = deque(maxlen=10000)  # deque supports .append() and auto-evicts old entries
_last_persona_dialogue_user_ts = BoundedDict(max_size=10000)
_last_persona_board_ts = BoundedDict(max_size=200)
class _BoundedPostSet(set):
    """Set bounded to max_size (trims oldest/lowest post numbers down to trim_to on overflow)."""
    def __init__(self, iterable=(), *, max_size: int = 3000, trim_to: int = 1500):
        super().__init__(iterable)
        self.max_size = max(1, int(max_size))
        self.trim_to = max(1, min(int(trim_to), self.max_size))
        self._enforce_limit()

    def _enforce_limit(self) -> None:
        if len(self) > self.max_size:
            drop_count = len(self) - self.trim_to
            for item in sorted(self)[:drop_count]:
                super().discard(item)

    def add(self, element: Any) -> None:
        super().add(element)
        self._enforce_limit()

    def update(self, *s: Any) -> None:
        super().update(*s)
        self._enforce_limit()


class _SafeLockBoundedDict(BoundedDefaultDict):
    """BoundedDefaultDict that never evicts currently locked asyncio.Lock instances."""
    def _enforce_limit(self):
        if len(self) <= self.max_size:
            return
        candidates = list(self.items())
        for key, val in candidates:
            if len(self) <= self.max_size:
                break
            if isinstance(val, asyncio.Lock) and val.locked():
                continue
            self.pop(key, None)


_persona_processed_posts: set[int] = _BoundedPostSet(max_size=3000, trim_to=1500)
last_persona_dialogue_user_ts = _last_persona_dialogue_user_ts
last_persona_board_ts = _last_persona_board_ts
_active_duels = {}
_cancelled_duels_by_creator: dict[str, float] = BoundedDict(max_size=2000)


def record_duel_cancelled_by_creator(challenger_id: int):
    """Marks a duel as revoked/cancelled by creator to alert late joiners."""
    from common.anon_identity import get_anon_id
    now = time.time()
    _cancelled_duels_by_creator[str(challenger_id)] = now
    _cancelled_duels_by_creator[get_anon_id(challenger_id)] = now
    # Evict entries older than 10 minutes
    for k, ts in list(_cancelled_duels_by_creator.items()):
        if now - ts > 600:
            _cancelled_duels_by_creator.pop(k, None)


def is_duel_cancelled_by_creator(challenger_id_or_token: Union[int, str]) -> bool:
    """Checks if a duel was cancelled/revoked by creator."""
    now = time.time()
    ts = _cancelled_duels_by_creator.get(str(challenger_id_or_token))
    if ts and (now - ts <= 600):
        return True
    return False


def make_duel_token(challenger_id: int) -> str:
    """
    Returns opaque token for duel button callback_data.
    Uses anon_id (e.g. 'Шолтер5') — one-way hash, no raw ID exposed,
    deterministic across restarts.
    """
    from common.anon_identity import get_anon_id
    return get_anon_id(challenger_id)


def resolve_duel_token(token: str) -> "int | None":
    """
    Resolves an anon_id token back to challenger user_id by scanning _active_duels.
    Returns None if no active duel matches.
    """
    from common.anon_identity import get_anon_id
    for ch_id in list(_active_duels.keys()):
        if get_anon_id(ch_id) == token or str(ch_id) == str(token):
            return ch_id
    return None

last_messages = deque(maxlen=200)
reaction_ratelimit = BoundedDefaultDict(float, max_size=20000)
current_deliveries = {}
posts_pending_deletion = set()

# Трекинг активных атак для ограничения спама (макс. 2 активных эффекта каждого типа на автора)
_ACTIVE_AUTHOR_ATTACKS: dict[str, dict[int, dict[int, float]]] = BoundedDefaultDict(
    lambda: BoundedDefaultDict(dict, max_size=5000), max_size=50
)
_GLOBAL_COMBAT_COOLDOWNS: dict[int, float] = BoundedDict(max_size=10000)
_TARGET_LAST_ATTACKED_TS: dict[int, float] = BoundedDict(max_size=10000)
_ATTACKER_SERIES_HISTORY: dict[int, list[float]] = BoundedDefaultDict(list, max_size=10000)
_VICTIM_ROB_COOLDOWNS: dict[int, float] = BoundedDict(max_size=10000)

def get_target_grief_protection_remaining(target_id: int) -> int:
    """
    Возвращает оставшееся время (сек) иммунитета цели от повторных атак (окно 90 сек).
    """
    now = time.time()
    last_attack = _TARGET_LAST_ATTACKED_TS.get(target_id, 0.0)
    if now < last_attack:
        return int(last_attack - now)
    return 0

def register_target_attack(target_id: int, duration_seconds: int = 90, attacker_id: int | None = None):
    """
    Регистрирует атаку на цель, включая окно анти-гриферской защиты (по умолчанию 90 сек / 1.5 мин).
    Защищает от эксплойта самоатаки: если attacker_id == target_id, иммунитет не дается.
    """
    if attacker_id is not None and attacker_id == target_id:
        return
    _TARGET_LAST_ATTACKED_TS[target_id] = max(_TARGET_LAST_ATTACKED_TS.get(target_id, 0.0), time.time() + duration_seconds)

def get_victim_rob_cooldown_remaining(target_id: int) -> int:
    """
    Возвращает оставшееся время (сек) иммунитета жертвы от повторных ограблений (1-2 минуты).
    """
    now = time.time()
    expire_ts = _VICTIM_ROB_COOLDOWNS.get(target_id, 0.0)
    if now < expire_ts:
        return int(expire_ts - now)
    return 0

def set_victim_rob_cooldown(target_id: int, cooldown_seconds: int | None = None):
    """
    Устанавливает кулдаун жертвы от повторных ограблений (рандом 1-2 минуты / 60-120 сек: больничка).
    """
    if cooldown_seconds is None:
        cooldown_seconds = random.randint(60, 120)
    _VICTIM_ROB_COOLDOWNS[target_id] = time.time() + cooldown_seconds

def calculate_escalating_combat_cooldown(attacker_id: int, base_seconds: int = 30) -> int:
    """
    Рассчитывает прогрессивный кулдаун для атакующего при частых сериях атак (эскалация спама).
    Динамичный бой: 30с -> 60с -> максимум 180с (3 мин).
    """
    now = time.time()
    history = _ATTACKER_SERIES_HISTORY[attacker_id]
    # Очищаем атаки старше 5 минут
    history = [ts for ts in history if now - ts < 300]
    history.append(now)
    _ATTACKER_SERIES_HISTORY[attacker_id] = history

    # Считаем атаки за последние 2 минуты
    recent_fast_attacks = sum(1 for ts in history if now - ts < 120)
    if recent_fast_attacks <= 1:
        return base_seconds
    elif recent_fast_attacks == 2:
        return base_seconds * 2
    else:
        return min(base_seconds * 3, max(base_seconds, 180)) # Максимум 3 мин кулдауна (не режет базовые >= 300с)

def get_combat_cooldown_remaining(user_id: int) -> int:
    """
    Возвращает количество секунд оставшегося глобального боевого кулдауна.
    """
    now = time.time()
    last = _GLOBAL_COMBAT_COOLDOWNS.get(user_id, 0)
    if now < last:
        return int(last - now)
    return 0

def set_combat_cooldown(user_id: int, cooldown_seconds: int = 30):
    """
    Устанавливает глобальный боевой кулдаун (с учетом прогрессивной эскалации, базовый 30с).
    """
    actual_cooldown = calculate_escalating_combat_cooldown(user_id, cooldown_seconds)
    _GLOBAL_COMBAT_COOLDOWNS[user_id] = time.time() + actual_cooldown

def clear_combat_cooldown(user_id: int):
    """
    Снимает глобальный боевой кулдаун (например, при снятии пены огнетушителя / аминазином).
    """
    _GLOBAL_COMBAT_COOLDOWNS.pop(user_id, None)

_GLOBAL_WORK_COOLDOWNS: Dict[int, Dict[str, int]] = BoundedDefaultDict(dict, max_size=20000)

def get_user_work_cooldowns(user_id: int) -> dict:
    return dict(_GLOBAL_WORK_COOLDOWNS[user_id])

def set_user_work_cooldown(user_id: int, job_id: str, timestamp: int):
    val = int(timestamp)
    if val <= 0:
        _GLOBAL_WORK_COOLDOWNS[user_id][job_id] = 0
    else:
        _GLOBAL_WORK_COOLDOWNS[user_id][job_id] = val

def reset_user_work_cooldown(user_id: int, job_id: Optional[str] = None):
    """Explicitly resets user work cooldown in memory (for Flash Ultra energy drink)."""
    if user_id in _GLOBAL_WORK_COOLDOWNS:
        if job_id is not None:
            _GLOBAL_WORK_COOLDOWNS[user_id][job_id] = 0
        else:
            _GLOBAL_WORK_COOLDOWNS[user_id].clear()

def sync_user_work_cooldowns(user_id: int, cooldowns: dict):
    if not isinstance(cooldowns, dict):
        return
    for j, ts in cooldowns.items():
        if isinstance(ts, (int, float)):
            val = int(ts)
            if val <= 0:
                _GLOBAL_WORK_COOLDOWNS[user_id][j] = 0
            else:
                _GLOBAL_WORK_COOLDOWNS[user_id][j] = max(_GLOBAL_WORK_COOLDOWNS[user_id].get(j, 0), val)

_USER_PARTYVAN_COOLDOWNS: Dict[int, float] = BoundedDict(max_size=10000)
_BOARD_PARTYVAN_COOLDOWNS: Dict[str, float] = BoundedDict(max_size=200)
_VICTIM_PARTYVAN_IMMUNITY: Dict[int, float] = BoundedDict(max_size=10000)  # user_id -> expires_at timestamp

# --- Алиасы с «абсолютным» интерфейсом (принимают expires_at timestamp) ---
# main.py вызывает set_partyvan_user_cooldown(user_id, current_time + 600)

def get_partyvan_user_cooldown(user_id: int) -> float:
    """Возвращает абсолютный timestamp окончания куладуна (0.0 если нет)."""
    return _USER_PARTYVAN_COOLDOWNS.get(user_id, 0.0)

def set_partyvan_user_cooldown(user_id: int, expires_at: float):
    """Устанавливает куладун пативэна для юзера (expires_at — абсолютный timestamp)."""
    _USER_PARTYVAN_COOLDOWNS[user_id] = expires_at

def get_partyvan_board_cooldown(board_id: str) -> float:
    """Возвращает абсолютный timestamp окончания куладуна доски (0.0 если нет)."""
    return _BOARD_PARTYVAN_COOLDOWNS.get(board_id, 0.0)

def set_partyvan_board_cooldown(board_id: str, expires_at: float):
    """Устанавливает куладун пативэна для доски (expires_at — абсолютный timestamp)."""
    _BOARD_PARTYVAN_COOLDOWNS[board_id] = expires_at

def get_partyvan_victim_immunity(user_id: int) -> float:
    """Возвращает абсолютный timestamp иммунитета жертвы (0.0 если нет)."""
    return _VICTIM_PARTYVAN_IMMUNITY.get(user_id, 0.0)

def set_partyvan_victim_immunity(user_id: int, expires_at: float):
    """Выставляет иммунитет от пативэна/мута для жертвы (в памяти и персистентно в SQLite)."""
    _VICTIM_PARTYVAN_IMMUNITY[user_id] = float(expires_at)
    try:
        loop = asyncio.get_running_loop()
        if loop and loop.is_running():
            from common.database import record_user_immunity
            from common.task_manager import spawn_task
            spawn_task(record_user_immunity(None, user_id, "partyvan", float(expires_at)), name="record_user_immunity")
    except (RuntimeError, Exception):
        pass

# --- Legacy-функции с delta-интерфейсом (оставляем для обратной совместимости) ---
def get_user_partyvan_cooldown_remaining(user_id: int) -> int:
    now = time.time()
    last = _USER_PARTYVAN_COOLDOWNS.get(user_id, 0.0)
    if now < last:
        return int(last - now)
    return 0

def set_user_partyvan_cooldown(user_id: int, cooldown_seconds: int = 600):
    _USER_PARTYVAN_COOLDOWNS[user_id] = time.time() + cooldown_seconds

def get_board_partyvan_cooldown_remaining(board_id: str) -> int:
    now = time.time()
    last = _BOARD_PARTYVAN_COOLDOWNS.get(board_id, 0.0)
    if now < last:
        return int(last - now)
    return 0

def set_board_partyvan_cooldown(board_id: str, cooldown_seconds: int = 300):
    _BOARD_PARTYVAN_COOLDOWNS[board_id] = time.time() + cooldown_seconds



def count_active_attacker_effects(item_type: str, attacker_id: int) -> int:
    """
    Возвращает количество одновременно активных жертв от данного атакующего для item_type.
    Автоматически очищает истекшие эффекты.
    """
    now = time.time()
    victim_map = _ACTIVE_AUTHOR_ATTACKS[item_type].get(attacker_id, {})
    expired = [tgt for tgt, exp in list(victim_map.items()) if exp <= now]
    for tgt in expired:
        victim_map.pop(tgt, None)
    return len(victim_map)

def register_attacker_effect(item_type: str, attacker_id: int, target_id: int, duration_seconds: float):
    """
    Регистрирует активный эффект атакующего на жертву.
    """
    now = time.time()
    _ACTIVE_AUTHOR_ATTACKS[item_type][attacker_id][target_id] = now + duration_seconds

_DAILY_SHOP_PURCHASES: dict[tuple[int, str, str], int] = BoundedDefaultDict(int, max_size=30000)

CANONICAL_SHOP_ITEM_ALIASES = {
    "trash": "lootbox_trash",
    "trash_lootbox": "lootbox_trash",
    "gold": "lootbox_gold",
    "gold_safe": "lootbox_gold",
    "whale": "lootbox_whale",
    "whale_safe": "lootbox_whale",
}

SHOP_DAILY_LIMITS = {
    "mute": 3,
    "partyvan": 2,
    "knife": 10,
    "shit": 20,
    "laxative": 6,
    "schizopill": 6,
    # Лутбоксы: лимит для сдерживания ботоводов (62k транзакций за 12ч = неприемлемо)
    "lootbox_trash": 100,
    "trash_lootbox": 100,
    "trash": 100,
    "lootbox_gold": 40,
    "gold_safe": 40,
    "gold": 40,
}

def get_user_daily_shop_buys(user_id: int, item: str) -> int:
    """Возвращает число покупок данного товара пользователем за текущие сутки UTC."""
    canonical_item = CANONICAL_SHOP_ITEM_ALIASES.get(item, item)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cnt = _DAILY_SHOP_PURCHASES.get((user_id, canonical_item, today_str), 0)
    if item != canonical_item and (user_id, item, today_str) in _DAILY_SHOP_PURCHASES:
        cnt = max(cnt, _DAILY_SHOP_PURCHASES[(user_id, item, today_str)])
    return cnt

def check_shop_purchase_limit(user_id: int, item: str) -> tuple[bool, int, int]:
    """
    Проверяет, не превышен ли суточный лимит покупок.
    Возвращает (is_allowed, current_count, max_limit).
    """
    canonical_item = CANONICAL_SHOP_ITEM_ALIASES.get(item, item)
    limit = SHOP_DAILY_LIMITS.get(canonical_item, SHOP_DAILY_LIMITS.get(item))
    if limit is None:
        return True, 0, 0
    current = get_user_daily_shop_buys(user_id, canonical_item)
    if current >= limit:
        return False, current, limit
    return True, current, limit

def record_shop_purchase(user_id: int, item: str):
    """Фиксирует покупку товара в суточный счетчик (in-memory и персистентно в SQLite)."""
    canonical_item = CANONICAL_SHOP_ITEM_ALIASES.get(item, item)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _DAILY_SHOP_PURCHASES[(user_id, canonical_item, today_str)] += 1
    if item != canonical_item:
        _DAILY_SHOP_PURCHASES[(user_id, item, today_str)] = _DAILY_SHOP_PURCHASES[(user_id, canonical_item, today_str)]
    try:
        loop = asyncio.get_running_loop()
        if loop and loop.is_running():
            from common.database import record_user_daily_limit
            from common.task_manager import spawn_task
            spawn_task(record_user_daily_limit(None, user_id, canonical_item, today_str, increment=1), name="record_user_daily_limit")
    except (RuntimeError, Exception):
        pass

async def record_shop_purchase_async(db, user_id: int, item: str) -> int:
    """Асинхронно фиксирует покупку в памяти и в SQLite (UserDailyLimits)."""
    canonical_item = CANONICAL_SHOP_ITEM_ALIASES.get(item, item)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _DAILY_SHOP_PURCHASES[(user_id, canonical_item, today_str)] += 1
    if item != canonical_item:
        _DAILY_SHOP_PURCHASES[(user_id, item, today_str)] = _DAILY_SHOP_PURCHASES[(user_id, canonical_item, today_str)]
    try:
        from common.database import record_user_daily_limit
        return await record_user_daily_limit(db, user_id, canonical_item, today_str, increment=1)
    except Exception:
        return _DAILY_SHOP_PURCHASES[(user_id, canonical_item, today_str)]

async def get_user_daily_shop_buys_async(db, user_id: int, item: str) -> int:
    """Возвращает число покупок с синхронизацией из SQLite (UserDailyLimits)."""
    canonical_item = CANONICAL_SHOP_ITEM_ALIASES.get(item, item)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        from common.database import get_user_daily_limit
        db_cnt = await get_user_daily_limit(db, user_id, canonical_item, today_str)
    except Exception:
        db_cnt = 0
    mem_cnt = get_user_daily_shop_buys(user_id, canonical_item)
    final_cnt = max(mem_cnt, db_cnt)
    _DAILY_SHOP_PURCHASES[(user_id, canonical_item, today_str)] = final_cnt
    if item != canonical_item:
        _DAILY_SHOP_PURCHASES[(user_id, item, today_str)] = final_cnt
    return final_cnt

async def check_shop_purchase_limit_async(db, user_id: int, item: str) -> tuple[bool, int, int]:
    """Асинхронно проверяет суточный лимит покупок с проверкой БД."""
    canonical_item = CANONICAL_SHOP_ITEM_ALIASES.get(item, item)
    limit = SHOP_DAILY_LIMITS.get(canonical_item, SHOP_DAILY_LIMITS.get(item))
    if limit is None:
        return True, 0, 0
    current = await get_user_daily_shop_buys_async(db, user_id, canonical_item)
    if current >= limit:
        return False, current, limit
    return True, current, limit


_ATTACK_WINDOW_SEC = 3600 # 1 hour
_MAX_TARGETS_PER_WINDOW = 8
_ATTACKER_TARGET_HISTORY: dict[int, list[tuple[float, int]]] = BoundedDict(max_size=10000)
_ATTACKER_ABUSE_WARNINGS: dict[int, int] = BoundedDict(max_size=10000)

def check_attack_abuse_limit(attacker_id: int, target_id: int) -> tuple[bool, str, int]:
    """
    Защита от массовых мутов и доносов (максимум 8 уникальных жертв за 1 час).
    Возвращает: (is_blocked: bool, outcome: str, fine_amount: int)
      - 'allowed': действие разрешено.
      - 'warning': 1-я попытка превысить порог (предупреждение, действие заблокировано).
      - 'spetsnaz_fine': 2-я+ попытка (штурм спецназа, деанон, штраф 1000₪, мут 1ч, действие заблокировано).
    """
    now = time.time()
    history = _ATTACKER_TARGET_HISTORY.setdefault(attacker_id, [])
    cutoff = now - _ATTACK_WINDOW_SEC
    history = [entry for entry in history if entry[0] > cutoff]
    _ATTACKER_TARGET_HISTORY[attacker_id] = history

    unique_targets = {t_id for _, t_id in history}

    if target_id in unique_targets or len(unique_targets) < _MAX_TARGETS_PER_WINDOW:
        history.append((now, target_id))
        return False, "allowed", 0

    warn_count = _ATTACKER_ABUSE_WARNINGS.get(attacker_id, 0)
    if warn_count == 0:
        _ATTACKER_ABUSE_WARNINGS[attacker_id] = 1
        return True, "warning", 0
    else:
        _ATTACKER_ABUSE_WARNINGS[attacker_id] = warn_count + 1
        return True, "spetsnaz_fine", 1000

def reset_combat_state():
    _GLOBAL_COMBAT_COOLDOWNS.clear()
    _TARGET_LAST_ATTACKED_TS.clear()
    _ACTIVE_AUTHOR_ATTACKS.clear()
    _ATTACKER_SERIES_HISTORY.clear()
    _VICTIM_ROB_COOLDOWNS.clear()
    _ATTACKER_TARGET_HISTORY.clear()
    _ATTACKER_ABUSE_WARNINGS.clear()
    _USER_PARTYVAN_COOLDOWNS.clear()
    _BOARD_PARTYVAN_COOLDOWNS.clear()
    _VICTIM_PARTYVAN_IMMUNITY.clear()


def _media_group_state_key(chat_id: int, media_group_id: str) -> str:
    return f"{chat_id}:{media_group_id}"

def _iter_message_ids_for_copy(mid_or_list):
    if isinstance(mid_or_list, list):
        return mid_or_list
    return (mid_or_list,)

def _drop_post_copy_maps_unlocked(post_num: int, drop_reverse: bool = True) -> int:
    copies_map = post_to_messages.pop(post_num, None)
    collage_map = collage_to_messages.pop(post_num, None)
    if not copies_map and not collage_map:
        return 0
    removed = 0
    for src_map in (copies_map, collage_map):
        if not src_map:
            continue
        for uid, mid_or_list in src_map.items():
            for mid in _iter_message_ids_for_copy(mid_or_list):
                if drop_reverse:
                    if message_to_post.pop((uid, mid), None) is not None:
                        removed += 1
                else:
                    removed += 1
    return removed

def _drop_user_copy_maps_unlocked(uids: set[int]) -> int:
    """
    Удаляет записи указанных пользователей из post_to_messages, collage_to_messages и message_to_post.
    Вызывается под storage_lock.
    """
    if not uids:
        return 0
    removed = 0
    for container in (post_to_messages, collage_to_messages):
        for post_num, copies_map in list(container.items()):
            if not isinstance(copies_map, dict):
                continue
            for uid in uids:
                mid_or_list = copies_map.pop(uid, None)
                if mid_or_list is not None:
                    for mid in _iter_message_ids_for_copy(mid_or_list):
                        if message_to_post.pop((uid, mid), None) is not None:
                            removed += 1
    return removed

async def remove_blocked_user_copies(uids: int | list[int] | set[int]) -> None:
    """
    Удаляет записи заблокировавших бота пользователей из post_to_messages,
    message_to_post и таблицы PostCopies в SQLite.
    """
    if isinstance(uids, int):
        uid_set = {uids} if uids > 0 else set()
    elif isinstance(uids, (list, set, tuple)):
        uid_set = {int(u) for u in uids if int(u) > 0}
    else:
        return
    if not uid_set:
        return

    async with storage_lock:
        _drop_user_copy_maps_unlocked(uid_set)

    try:
        from common.db_pool import get_pool, db_transaction
        db = await get_pool()
        uid_list = list(uid_set)
        chunk_size = 500
        async with db_transaction(db):
            for i in range(0, len(uid_list), chunk_size):
                chunk = uid_list[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(f"DELETE FROM PostCopies WHERE recipient_id IN ({placeholders})", chunk)
                await db.execute(f"DELETE FROM CollageCopies WHERE recipient_id IN ({placeholders})", chunk)
    except Exception as e:
        runtime_logger.warning("Error deleting PostCopies for blocked users: %s", e)

def _trim_post_copy_maps_unlocked(max_posts: int) -> tuple[int, int]:
    if max_posts < 0:
        return 0, 0
    removed_posts = 0
    removed_reverse = 0
    for container in (post_to_messages, collage_to_messages):
        excess = len(container) - max_posts
        if excess <= 0:
            continue
        stale_posts = list(container) if max_posts == 0 else [k for k, _ in zip(container, range(excess))]
        removed_posts += len(stale_posts)
        for post_num in stale_posts:
            copies_map = container.pop(post_num, None)
            if copies_map:
                removed_reverse += sum(len(_iter_message_ids_for_copy(v)) for v in copies_map.values())
    return removed_posts, removed_reverse

def _trim_messages_storage_unlocked(max_posts: int) -> int:
    if max_posts < 0:
        return 0
    excess = len(messages_storage) - max_posts
    if excess <= 0:
        return 0
    if max_posts == 0:
        stale_posts = list(messages_storage)
    else:
        stale_posts = [k for k, _ in zip(messages_storage, range(excess))]
    removed = 0
    for post_num in stale_posts:
        if messages_storage.pop(post_num, None) is not None:
            removed += 1
    return removed



market_state = {
    'event_text': 'Цены стабильны. Никаких событий.',
    'multipliers': {},
    'last_update': 0
}
is_shutting_down = False
drain_shutdown_requested = False
shutdown_event = None


def request_drain_shutdown() -> None:
    global drain_shutdown_requested
    drain_shutdown_requested = True


def mark_shutting_down() -> None:
    global is_shutting_down
    is_shutting_down = True
    if 'shutdown_event' in globals() and shutdown_event is not None:
        shutdown_event.set()
durable_delivery_stats = {
    'enabled': True,
    'persisted': 0,
    'persist_failed': 0,
    'deleted': 0,
    'restored_items': 0,
    'restored_recipients': 0,
    'restore_deleted_empty': 0,
    'db_loads': 0,
    'failed_queue_upserts': 0,
    'failed_queue_deletes': 0,
    'invalid_recipients': 0,
}
weekly_active_users = {board: set() for board in BOARDS}


def _prepare_queue_item(board_id: str, item: dict) -> dict:
    if isinstance(item, dict):
        item.setdefault('board_id', board_id)
        item.setdefault('enqueued_at', time.time())
    return item

GLOBAL_BOTS = {} # Словарь для хранения всех экземпляров ботов

class LazyStorageLock:
    """Loop-aware lazy asyncio.Lock wrapper safe across multiple event loops/tests."""
    def __init__(self):
        self._locks_by_loop: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
        self._fallback_lock: Optional[asyncio.Lock] = None

    @property
    def lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if self._fallback_lock is None:
                self._fallback_lock = asyncio.Lock()
            return self._fallback_lock
        try:
            existing = self._locks_by_loop.get(loop)
            if existing is None:
                existing = asyncio.Lock()
                self._locks_by_loop[loop] = existing
            return existing
        except TypeError:
            if self._fallback_lock is None:
                self._fallback_lock = asyncio.Lock()
            return self._fallback_lock

    async def __aenter__(self):
        await self.lock.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.lock.release()

storage_lock = LazyStorageLock()  # Ленивая блокировка для доступа к messages_storage, post_to_messages и т.д.

board_data = defaultdict(lambda: {
    'anime_mode': False,
    'zaputin_mode': False,
    'slavaukraine_mode': False,
    'suka_blyat_mode': False,
    'polish_mode': False,
    'warhammer_mode': False,
    'imperial_mode': False,
    'gopnik_mode': False,
    'schizo_mode': False,
    'matrix_mode': False,
    'america_mode': False,
    'holiday_mode': False,
    'oldweb_mode': False,
    'jewish_mode': False,
    'rus_mode': False,
    'abu_mode': False,
    'last_suka_blyat': None,
    'suka_blyat_counter': 0,
    'last_mode_activation': None,
    'active_mode_task': None, # Хранит задачу на отключение текущего режима
    'last_deanon_time': 0, # Время последнего успешного вызова /deanon
    'last_summarize_time': 0, # Время последнего успешного вызова /summarize
    'last_roll_time': BoundedDefaultDict(float, max_size=10000), # Время последнего ролла для кулдауна рулетки
    'last_info_command_time': BoundedDefaultDict(float, max_size=10000), # Кулдаун для /stats, /active
    'last_texts': BoundedDefaultDict(lambda: deque(maxlen=5), max_size=10000),
    'last_stickers': BoundedDefaultDict(lambda: deque(maxlen=5), max_size=10000),
    'last_animations': BoundedDefaultDict(lambda: deque(maxlen=5), max_size=10000),
    'last_audios': BoundedDefaultDict(lambda: deque(maxlen=5), max_size=10000),
    'spam_violations': BoundedDefaultDict(dict, max_size=5000),
    'spam_tracker': BoundedDefaultDict(list, max_size=10000),
    'spam_filter_words': set(),
    'mutes': {},
    'shadow_mutes': {},
    'reaction_rate_tracker': BoundedDefaultDict(lambda: deque(maxlen=5), max_size=10000), # Для глобального лимита скорости реакций
    'reaction_banned_users': set(), # Пользователи, которым запрещено ставить реакции
    'reaction_queue': BoundedDefaultDict(deque, max_size=5000), # Очередь post_num для отложенной обработки реакций
    'last_reaction_process_time': BoundedDefaultDict(float, max_size=10000), # Время последней обработки из очереди
    'users': {
        'active': set(),
        'banned': set()
    },
    'single_photo_counter': BoundedDefaultDict(int, max_size=10000), # Трекер для одиночных фото
    'last_photo_group_id': BoundedDefaultDict(str, max_size=10000),  # Чтобы отличать разные группы
    'user_settings': defaultdict(lambda: {'nsfw': False, 'hide': set(), 'disable_ai_roasts': False, 'hide_ai_slop': False, 'lie_media': False, 'is_isolated': False}),
    'active_pin': None,
    'message_counter': BoundedDefaultDict(int, max_size=10000),
    'last_user_msgs': BoundedDict(max_size=10000),
    'last_activity': BoundedDict(max_size=15000),
    'threads_data': {},  # {thread_id: {'op_id', 'title', ...}}
    'user_state': BoundedDict(max_size=15000),    # {user_id: {'location', 'last_seen_main', ...}}
    'thread_locks': _SafeLockBoundedDict(asyncio.Lock, max_size=2000), #  Словарь для блокировок тредов
    'anime_strict_limits': {5920818088}, # Список ID с жестким ограничением (ID спамера добавлен сразу)
    'anime_daily_tracker': BoundedDefaultDict(lambda: {'count': 0, 'reset_at': 0.0}, max_size=10000), # Суточный счетчик
})

state = {
    'post_counter': 0,
}

MODE_FLAGS = ['anime_mode', 'zaputin_mode', 'slavaukraine_mode', 'suka_blyat_mode', 'polish_mode', 'warhammer_mode', 'imperial_mode', 'gopnik_mode', 'schizo_mode', 'matrix_mode', 'america_mode', 'holiday_mode', 'oldweb_mode', 'jewish_mode', 'rus_mode', 'abu_mode']
shadow_fake_post_counters = BoundedDict(max_size=5000)


BOT_MESSAGES_STORAGE_LIMIT = int(os.getenv("BOT_MESSAGES_STORAGE_LIMIT", "12000"))
BOT_MESSAGE_TO_POST_LIMIT = int(os.getenv("BOT_MESSAGE_TO_POST_LIMIT", "50000"))
BOT_COPY_CACHE_POST_LIMIT = int(os.getenv("BOT_COPY_CACHE_POST_LIMIT", "300"))
MAX_COPY_MAP_POSTS_IN_MEMORY = BOT_COPY_CACHE_POST_LIMIT
MAX_MESSAGES_IN_MEMORY = BOT_MESSAGES_STORAGE_LIMIT
messages_storage = BoundedDict(max_size=BOT_MESSAGES_STORAGE_LIMIT)
post_to_messages = BoundedDict(max_size=BOT_COPY_CACHE_POST_LIMIT)
collage_to_messages = BoundedDict(max_size=BOT_COPY_CACHE_POST_LIMIT)
message_to_post = BoundedDict(max_size=BOT_MESSAGE_TO_POST_LIMIT)

@dataclass
class BroadcastConfig:
    bot_instance: Bot
    board_id: str
    recipients: set
    content: dict
    reply_info: dict | None = None
    keyboard: InlineKeyboardMarkup | None = None
    verbose: bool = False
    queue_enqueued_at: float | None = None
    queue_wait_sec: float | None = None
    delivery_phase: str = "full"
    delivery_original_recipients: int | None = None
    delivery_deferred_recipients: int = 0


# --- Extracted from main.py (Phase 3) ---
THREAD_BOARDS = {'thread', 'test'} # Доски, на которых будет работать система тредов

locally_created_posts = deque(maxlen=500)

async def enqueue_board_message(board_id: str, item: dict) -> bool:
    """
    Кладёт сообщение в очередь доставки доски.

    Возвращает True при успехе. Неизвестная доска раньше давала голый KeyError:
    вызывающий код к этому моменту уже успевал записать пост в БД и
    messages_storage, поэтому пост оставался в базе, но никогда не доставлялся,
    а исключение рвало хендлер. Теперь это громкая запись в лог и False.
    """
    queue = message_queues.get(board_id)
    if queue is None:
        runtime_logger.error(
            "enqueue_unknown_board board=%s post=%s known=%s",
            board_id,
            item.get("post_num") if isinstance(item, dict) else None,
            ",".join(sorted(message_queues)),
        )
        return False
    prepared = _prepare_queue_item(board_id, item)
    if isinstance(prepared, dict) and not prepared.get("durable_delivery_id"):
        try:
            from delivery_manager import _persist_durable_delivery_item
            await _persist_durable_delivery_item(board_id, prepared, "enqueue_fresh")
        except Exception as e:
            runtime_logger.warning("Failed to persist durable delivery item on enqueue: %s", e)
    await queue.put(prepared)
    return True
# (pending_edit_tasks and pending_edit_lock are defined at top of shared_state.py)


# --- Archive Config ---
def _parse_archive_mirror_channels() -> list[int]:
    raw = os.getenv("ARCHIVE_CHANNELS") or os.getenv("MIRROR_CHANNELS")
    if raw:
        channels = []
        for ch in raw.split(","):
            ch = ch.strip()
            if ch:
                try:
                    cid = int(ch)
                    if cid != 0:
                        channels.append(cid)
                except ValueError:
                    pass
        if channels:
            return channels
    archive_single = os.getenv("ARCHIVE_CHANNEL_ID")
    if archive_single:
        try:
            cid = int(archive_single.strip())
            if cid != 0:
                return [cid]
        except ValueError:
            pass
    return [-1003549106152, -1003651702446, -1003614166511]

MIRROR_CHANNELS = _parse_archive_mirror_channels()

ARCHIVE_CHANNEL_ID = int(os.getenv("ARCHIVE_CHANNEL_ID", -1002827087363))

ARCHIVE_POSTING_BOT_ID = 'test'

AUTHORIZED_ARCHIVE_BOTS = {'b', 'a', 'test', 'sex', 'int', 'po', 'vg', 'thread', 'meta', 'trash', 'ai', 'news', 'tech', 'me', 'sci', 'h', 'soc', 'bunker', 'fit', 'fa', 'biz', 'mu', 'tv', 'au', 'vt', 'x', 'v', 'wh40k'}

SPECIAL_NUMERALS_CONFIG = {
    4: {'label': 'Квадрипл', 'emojis': ('🎯', '🚀', '🔥', '🍀')},
    5: {'label': 'Пентипл', 'emojis': ('🏆', '⭐', '🥇', '💫')},
    6: {'label': 'Секстипл', 'emojis': ('💎', '👑', ' JACKPOT ', '🤩')},
    7: {'label': 'Септипл', 'emojis': ('🤯', '🌌', '🌠', '🪐')},
    8: {'label': 'Октипл', 'emojis': ('🦄', '👽', '💠', '🔱')}
}


# --- Thread Pools ---
save_executor = ThreadPoolExecutor(max_workers=2)

ROULETTE_EVENTS = []

def _safe_len(value) -> int:
    try:
        return len(value)
    except Exception:
        return -1

# Globals Extracted
_stats_cache: dict = BoundedDict(max_size=100)   # board_id -> {ts: float, photos: list[bytes]}
_stats_cooldown_tracker = BoundedDict(max_size=10000)
# _active_duels defined at top of file
_duel_cooldowns: dict = BoundedDict(max_size=10000) # user_id -> timestamp
_PASSPORT_DATA = {
    'ru': {
        'mental': ["Вялотекущая шизофрения", "Педераст", "Газонюх", "Терминальная стадия двачевания", "ПТСР после /po/", "Синдром Туретта", "Одержимость трапами", "Асексуал (насильно)", "Ньюфаг с деменцией", "Свидетель Вайпа", "Жертва психиатрии", "Пиздабол", "Мамкин анархист", "Солевой", "Овощ", "Гигачад (нет)"],
        'inv': ["Справка из дурки", "Трусы с чиркашом", "Банка 'Ягуара'", "Диск с ЦП", "Онахол", "Дакимакура", "Вентилятор", "Флешка с ЦП", "Диплом шараги", "Усы Сталина", "Резиновая вагина (б/у)", "Пакет с пакетами", "Мать (продана)", "Шприц", "Носок (стоячий)", "Тетрадь смерти", "ЕОТ (в мечтах)", "Биткоин (нарисованный)", "15 рублей", "Вейп", "Повестка"],
        'sec': ["Дрочит на фурри", "Любитель лоликона", "Стучит товарищу майору", "Любит унижения", "Мечтает стать модером", "Смотрит цп", "Не мылся год", "Не девственник (врет)", "Боится женщин", "Ест кал", "Хочет в Польшу", "Верит в плоскую землю", "Украл у мамки деньги", "Плачет после секса"]
    },
    'en': {
        'mental': ["Chronic Schizophrenia", "Terminal 4chan addiction", "PTSD after /pol/", "Tourette's", "Trap obsession", "Incel (forced)", "Dementia Zoomer", "Wipe Witness", "Psych ward victim", "Pathological liar", "Basement anarchist", "Meth head", "Vegetable", "Gigachad (not)"],
        'inv': ["Autism certificate", "Stained underwear", "Monster Energy", "Fan (for shit)", "CP Flash drive (fake)", "College debt", "Hitler's moustache", "Used waifu pillow", "Bag of bags", "Sold mom", "Syringe", "Cum sock (stiff)", "Death Note", "GF (imaginary)", "Bitcoin (drawn)", "0.01$", "Vape", "Draft notice"],
        'sec': ["Jerks to furries", "Snitch for FBI", "Loves humiliation", "Wants to be janny", "Watches loli", "Hasn't showered in 2024", "Fake virgin", "Scared of women", "Eats bugs", "Wants to go to Brazil", "Flat earther", "Stole mom's credit card", "Cries while pooping"]
    },
    'jp': {
        'mental': ["統合失調症", "2ch中毒末期", "政治厨PTSD", "トゥレット症候群", "男の娘中毒", "非モテ（強制）", "認知症ズーマー", "祭り目撃者", "精神科の犠牲者", "虚言癖", "ママのアナキスト", "ヤク中", "植物人間", "ギガチャド（嘘）"],
        'inv': ["障害者手帳", "シミ付きパンツ", "ストロングゼロ", "扇風機（クソ用）", "ロリ画像USB", "Fラン大学の学位", "スターリンの髭", "中古オナホ", "レジ袋の山", "売られた母", "注射器", "カチカチの靴下", "デスノート", "脳内彼女", "ビットコイン（絵）", "15ルーブル", "Vape", "赤紙"],
        'sec': ["ケモナー", "警察の犬", "ドM", "削除人になりたい", "ロリコン", "1年風呂入ってない", "童貞（嘘）", "女性恐怖症", "食糞", "異世界に行きたい", "地球平面説信者", "親の金盗んだ", "うんこ中に泣く"]
    }
}
OP_COMMAND_COOLDOWN = 60 # 1 минута кулдауна для команд модерации ОПа в треде
ROAST_COOLDOWN = 300 # 5 минут кулдауна для авто-прожарки и /roast

ANIME_CMD_COOLDOWN = 25 # 25 секунд

anime_cmd_lock = LazyLock()

info_cmd_lock = LazyLock() # Кулдаун для команд /stats, /active

DEANON_COOLDOWN = 180  # 3 минуты

deanon_lock = LazyLock()

roulette_lock = LazyLock()

WEEKLY_ACTIVE_DAYS = max(1, BOT_WEEKLY_ACTIVE_DAYS)

ANIME_MEDIA_CONCURRENCY = max(1, BOT_ANIME_MEDIA_CONCURRENCY)

ANIME_URL_FETCH_TIMEOUT_SEC = max(3.0, float(BOT_ANIME_URL_FETCH_TIMEOUT_SEC))

ANIME_URL_FETCH_TOTAL_SEC = max(ANIME_URL_FETCH_TIMEOUT_SEC, float(BOT_ANIME_URL_FETCH_TOTAL_SEC))

ANIME_URL_FETCH_PARALLEL = max(1, int(BOT_ANIME_URL_FETCH_PARALLEL))

ANIME_DOWNLOAD_TIMEOUT_SEC = max(5.0, float(BOT_ANIME_DOWNLOAD_TIMEOUT_SEC))

ANIME_DOWNLOAD_TOTAL_SEC = max(ANIME_DOWNLOAD_TIMEOUT_SEC, float(BOT_ANIME_DOWNLOAD_TOTAL_SEC))

ANIME_DOWNLOAD_PARALLEL = max(1, int(BOT_ANIME_DOWNLOAD_PARALLEL))

ANIME_REFILL_ROUNDS = max(0, int(BOT_ANIME_REFILL_ROUNDS))

anime_media_gate = asyncio.Semaphore(ANIME_MEDIA_CONCURRENCY)

@dataclass
class ShadowRejectContext:
    bot: Bot
    board_id: str
    user_id: int
    content: dict
    reply_to_post: int | None = None
    stream: str = 'ru'
    reply_to_message_id: int | None = None
    drop_source: str = ""
    drop_reason: str = ""

@dataclass
class NewPostParams:
    bot_instance: Bot
    board_id: str
    user_id: int
    content: dict
    reply_to_post: int | None
    is_shadow_muted: bool
    stream: str = 'ru'
    reply_to_message_id: int | None = None
    chat_type: str = 'private'

STOP_WORDS = set([
    'и', 'в', 'во', 'не', 'что', 'он', 'на', 'я', 'с', 'со', 'как', 'а', 'то',
    'все', 'она', 'так', 'его', 'но', 'да', 'ты', 'к', 'у', 'же', 'вы', 'за',
    'бы', 'по', 'только', 'ее', 'мне', 'было', 'вот', 'от', 'меня', 'еще',
    'нет', 'о', 'из', 'ему', 'теперь', 'когда', 'даже', 'ну', 'вдруг', 'ли',
    'если', 'уже', 'или', 'ни', 'быть', 'был', 'него', 'до', 'вас', 'нибудь',
    'опять', 'уж', 'вам', 'ведь', 'там', 'потом', 'себя', 'ничего', 'ей',
    'может', 'они', 'тут', 'где', 'есть', 'надо', 'ней', 'для', 'мы', 'тебя',
    'их', 'чем', 'была', 'сам', 'чтоб', 'без', 'будто', 'чего', 'раз', 'тоже',
    'себе', 'под', 'будет', 'ж', 'тогда', 'кто', 'этот', 'того', 'потому',
    'этого', 'какой', 'совсем', 'ним', 'здесь', 'этом', 'один', 'почти', 'мой',
    'тем', 'чтобы', 'нее', 'сейчас', 'были', 'куда', 'зачем', 'всех', 'никогда',
    'можно', 'при', 'наконец', 'два', 'об', 'другой', 'хоть', 'после', 'над',
    'больше', 'тот', 'через', 'эти', 'нас', 'про', 'всего', 'них', 'какая',
    'много', 'разве', 'три', 'эту', 'моя', 'впрочем', 'хорошо', 'свою', 'этой',
    'перед', 'иногда', 'лучше', 'чуть', 'том', 'нельзя', 'такой', 'им', 'более',
    'всегда', 'конечно', 'всю', 'между', 'это', 'просто', 'блин', 'бля', 'ебать'
])


# --- Extracted from main.py Phase 9 (Helpers) ---
# reaction_ratelimit, author_reaction_notify_tracker, author_reaction_notify_lock initialized at top of file
_DUEL_TIMEOUT = 600       # 10 минут на принятие (адаптировано под темп борды)


def prune_shared_state(now: float | None = None) -> dict[str, int]:
    """
    Reclaims expired / orphaned entries across shared_state containers.
    Safe to call synchronously on the event loop or from tests.
    """
    ts_now = time.time() if now is None else float(now)
    removed: dict[str, int] = {}

    def _note(key: str, count: int) -> None:
        if count > 0:
            removed[key] = count

    # 1. Done edit tasks & media group timers
    done_edits = [k for k, t in list(pending_edit_tasks.items()) if hasattr(t, "done") and t.done()]
    for k in done_edits:
        pending_edit_tasks.pop(k, None)
    _note("pending_edit_tasks", len(done_edits))

    done_timers = [k for k, t in list(media_group_timers.items()) if hasattr(t, "done") and t.done()]
    for k in done_timers:
        media_group_timers.pop(k, None)
    _note("media_group_timers", len(done_timers))

    # 2. Stale _stats_cache entries (older than 1h)
    stale_stats = []
    for k, v in list(_stats_cache.items()):
        if isinstance(v, dict):
            try:
                if (ts_now - float(v.get("ts", 0.0) or 0.0)) > 3600:
                    stale_stats.append(k)
            except (TypeError, ValueError):
                stale_stats.append(k)
    for k in stale_stats:
        _stats_cache.pop(k, None)
    _note("_stats_cache", len(stale_stats))

    # 3. Cancelled duels older than 10 min
    stale_cancelled = []
    for k, ts in list(_cancelled_duels_by_creator.items()):
        try:
            if ts_now - float(ts) > 600:
                stale_cancelled.append(k)
        except (TypeError, ValueError):
            stale_cancelled.append(k)
    for k in stale_cancelled:
        _cancelled_duels_by_creator.pop(k, None)
    _note("_cancelled_duels_by_creator", len(stale_cancelled))

    # 4. Bounded set trims
    if len(_persona_processed_posts) > 3000:
        excess = len(_persona_processed_posts) - 1500
        for p in sorted(_persona_processed_posts)[:excess]:
            _persona_processed_posts.discard(p)
        _note("_persona_processed_posts", excess)

    if len(posts_pending_deletion) > 1000:
        excess = len(posts_pending_deletion) - 500
        for p in sorted(posts_pending_deletion)[:excess]:
            posts_pending_deletion.discard(p)
        _note("posts_pending_deletion", excess)

    # 5. Combat/duel/work/shop TTL sweeps
    for name, mapping in (
        ("_GLOBAL_COMBAT_COOLDOWNS", _GLOBAL_COMBAT_COOLDOWNS),
        ("_TARGET_LAST_ATTACKED_TS", _TARGET_LAST_ATTACKED_TS),
        ("_VICTIM_ROB_COOLDOWNS", _VICTIM_ROB_COOLDOWNS),
        ("_USER_PARTYVAN_COOLDOWNS", _USER_PARTYVAN_COOLDOWNS),
        ("_VICTIM_PARTYVAN_IMMUNITY", _VICTIM_PARTYVAN_IMMUNITY),
    ):
        expired = []
        for k, exp in list(mapping.items()):
            try:
                if float(exp) <= ts_now:
                    expired.append(k)
            except (TypeError, ValueError):
                expired.append(k)
        for k in expired:
            mapping.pop(k, None)
        _note(name, len(expired))

    for name, mapping, ttl in (
        ("_duel_cooldowns", _duel_cooldowns, 3600.0),
        ("_stats_cooldown_tracker", _stats_cooldown_tracker, 3600.0),
        ("_last_persona_dialogue_user_ts", _last_persona_dialogue_user_ts, 86400.0),
        ("reaction_ratelimit", reaction_ratelimit, 86400.0),
    ):
        expired = []
        for k, ts in list(mapping.items()):
            try:
                if (ts_now - float(ts)) > ttl:
                    expired.append(k)
            except (TypeError, ValueError):
                expired.append(k)
        for k in expired:
            mapping.pop(k, None)
        _note(name, len(expired))

    today_str = datetime.fromtimestamp(ts_now, tz=timezone.utc).strftime("%Y-%m-%d")
    stale_shop = [
        k for k in list(_DAILY_SHOP_PURCHASES.keys())
        if isinstance(k, tuple) and len(k) >= 3 and k[2] != today_str
    ]
    for k in stale_shop:
        _DAILY_SHOP_PURCHASES.pop(k, None)
    _note("_DAILY_SHOP_PURCHASES", len(stale_shop))

    return removed

# Explicitly export helpers so 'from shared_state import *' picks them up.
__all__ = [
    '_GLOBAL_COMBAT_COOLDOWNS',
    '_GLOBAL_WORK_COOLDOWNS',
    'get_user_work_cooldowns',
    'set_user_work_cooldown',
    'sync_user_work_cooldowns',
    'get_user_partyvan_cooldown_remaining',
    'set_user_partyvan_cooldown',
    'get_board_partyvan_cooldown_remaining',
    'set_board_partyvan_cooldown',
    '_ACTIVE_AUTHOR_ATTACKS',
    '_TARGET_LAST_ATTACKED_TS',
    '_ATTACKER_SERIES_HISTORY',
    '_ATTACKER_TARGET_HISTORY',
    '_ATTACK_WINDOW_SEC',
    '_ATTACKER_ABUSE_WARNINGS',
    '_PASSPORT_DATA',
    '_stats_cooldown_tracker',
    '_VICTIM_ROB_COOLDOWNS',
    'get_target_grief_protection_remaining',
    'register_target_attack',
    'get_victim_rob_cooldown_remaining',
    'set_victim_rob_cooldown',
    'calculate_escalating_combat_cooldown',
    'get_combat_cooldown_remaining',
    'set_combat_cooldown',
    'clear_combat_cooldown',
    'count_active_attacker_effects',
    'register_attacker_effect',
    'check_attack_abuse_limit',
    'RE_REPLY_QUOTE',
    'RE_REPLY_QUOTE_FORMAT',
    'RE_MULTI_REPLY',
    'RE_MULTI_REPLY_LOCAL',
    'BOARDS',
    'normalize_storage_timestamp',
    'message_queues',
    'runtime_logger',
    'POSITIVE_REACTIONS',
    'LAUGHING_REACTIONS',
    'NEGATIVE_REACTIONS',
    'CLOWN_REACTION',
    'THINKING_REACTIONS',
    'SHOCK_REACTIONS',
    'SAD_REACTIONS',
    'POLITICAL_REACTIONS',
    'SYMBOLIC_REACTIONS',
    'INSULT_REACTIONS',
    'MAT_WORDS',
    'BEST_CHANNEL_ID',
    'LIKES_THRESHOLD',
    'AUTHOR_NOTIFY_LIMIT_PER_MINUTE',
    'ENABLE_MULTILANG',
    'QUICK_QUOTE_POST_DISTANCE',
    'PRIORITY_DELIVERY_ENABLED',
    'DELIVERY_INITIAL_CHUNK_SIZE',
    'DELIVERY_MIN_CHUNK_SIZE',
    'DELIVERY_PER_RECIPIENT_TIMEOUT_SEC',
    'DELIVERY_PHASE_GUARD_SEC',
    'DELIVERY_MAX_RECIPIENT_RETRIES',
    'DELIVERY_SLOW_PHASE_SEC',
    'DELIVERY_TELEGRAM_REQUEST_TIMEOUT_SEC',
    'DURABLE_DELIVERY_QUEUE_ENABLED',
    'MAX_COPY_MAP_POSTS_IN_MEMORY',
    'MAX_MESSAGES_IN_MEMORY',
    'PRIORITY_PHASE_BUDGET_SEC',
    'PASSIVE_PHASE_BUDGET_SEC',
    'author_reaction_notify_lock',
    'author_reaction_notify_tracker',
    'pending_edit_lock',
    'pending_edit_tasks',
    'current_media_groups',
    'media_group_creation_lock',
    'media_group_timers',
    'sent_media_groups',
    '_last_persona_dialogue_user_ts',
    '_last_persona_board_ts',
    'last_persona_dialogue_user_ts',
    'last_persona_board_ts',
    '_active_duels',
    '_duel_cooldowns',
    '_stats_cache',
    'last_messages',
    'reaction_ratelimit',
    '_media_group_state_key',
    '_iter_message_ids_for_copy',
    '_drop_post_copy_maps_unlocked',
    '_drop_user_copy_maps_unlocked',
    'remove_blocked_user_copies',
    '_trim_post_copy_maps_unlocked',
    '_trim_messages_storage_unlocked',
    'is_shutting_down',
    'drain_shutdown_requested',
    'shutdown_event',
    'request_drain_shutdown',
    'mark_shutting_down',
    'durable_delivery_stats',
    'weekly_active_users',
    '_prepare_queue_item',
    'GLOBAL_BOTS',
    'LazyStorageLock',
    'storage_lock',
    'board_data',
    'state',
    'MODE_FLAGS',
    'shadow_fake_post_counters',
    'BoundedDict',
    'BoundedDefaultDict',
    'prune_shared_state',
    'messages_storage',
    'post_to_messages',
    'collage_to_messages',
    'message_to_post',
    'BroadcastConfig',
    'THREAD_BOARDS',
    'locally_created_posts',
    'enqueue_board_message',
    'current_deliveries',
    'posts_pending_deletion',
    'market_state',
    'MIRROR_CHANNELS',
    'ARCHIVE_CHANNEL_ID',
    'ARCHIVE_POSTING_BOT_ID',
    'AUTHORIZED_ARCHIVE_BOTS',
    'SPECIAL_NUMERALS_CONFIG',
    'save_executor',
    'ROULETTE_EVENTS',
    '_safe_len',
    '_stats_cooldown_tracker',
    '_PASSPORT_DATA',
    'OP_COMMAND_COOLDOWN',
    'ANIME_CMD_COOLDOWN',
    'anime_cmd_lock',
    'info_cmd_lock',
    'DEANON_COOLDOWN',
    'deanon_lock',
    'roulette_lock',
    'WEEKLY_ACTIVE_DAYS',
    'ANIME_MEDIA_CONCURRENCY',
    'ANIME_URL_FETCH_TIMEOUT_SEC',
    'ANIME_URL_FETCH_TOTAL_SEC',
    'ANIME_URL_FETCH_PARALLEL',
    'ANIME_DOWNLOAD_TIMEOUT_SEC',
    'ANIME_DOWNLOAD_TOTAL_SEC',
    'ANIME_DOWNLOAD_PARALLEL',
    'ANIME_REFILL_ROUNDS',
    'anime_media_gate',
    'ShadowRejectContext',
    'NewPostParams',
    'STOP_WORDS',
    '_DUEL_TIMEOUT',
    'make_duel_token',
    'resolve_duel_token',
    'ROAST_COOLDOWN',
    'get_user_daily_shop_buys',
    'get_user_daily_shop_buys_async',
    'record_shop_purchase',
    'record_shop_purchase_async',
    'set_partyvan_victim_immunity',
    'get_partyvan_victim_immunity',
    'set_partyvan_user_cooldown',
    'get_partyvan_user_cooldown',
    'set_partyvan_board_cooldown',
    'get_partyvan_board_cooldown',
    'BOT_MESSAGE_TO_POST_LIMIT',
    'BOT_COPY_CACHE_POST_LIMIT',
    'BOT_MESSAGES_STORAGE_LIMIT',
    'check_shop_purchase_limit',
]

