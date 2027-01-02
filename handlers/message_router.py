import shared_state
from aiogram.types import Message
from aiogram import Router, types

message_router = Router()

import asyncio
from datetime import datetime, timedelta, timezone, UTC
import json
import logging
import random
import re
import time
from typing import Optional, Any, List, Dict, Set, Tuple
from aiogram import Bot, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

logger = logging.getLogger(__name__)

def safe_format_log_text(text: str | None, max_len: int = 120) -> str:
    """Safely formats log strings to prevent mojibake and encoding corruption."""
    if not text:
        return ""
    cleaned = str(text).replace("\r", " ").replace("\n", " ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len - 3] + "..."
    return cleaned

import itertools
from common.config import *
from common.board_config import BOARD_CONFIG
from common.html_utils import escape_html
from common.text_utils import clean_html_tags, sanitize_html
from common.database import (
    get_post_by_num, update_post_content, get_pool, get_max_post_num,
    add_or_activate_user, deduct_user_global_balance, find_post_by_file_id,
    record_user_transaction,
)
from common.db_pool import db_lock, db_transaction, LazyLock
from common.forward_utils import is_forward_message, is_forwarded_from_bot, contains_board_post_header, format_forwarded_quote
from post_helpers import _quote_info_from_content
from shared_state import *
from shared_state import (
    _media_group_state_key,
    _active_duels,
    _DUEL_TIMEOUT,
    _trim_messages_storage_unlocked,
    _trim_post_copy_maps_unlocked,
    MAX_COPY_MAP_POSTS_IN_MEMORY,
    MAX_MESSAGES_IN_MEMORY,
)

from common.task_manager import spawn_task
from common.anon_identity import get_anon_id
from delivery_manager import execute_delayed_edit, complete_media_group_after_delay

# Bounded per-(author_id, board_id) accumulators used as fallback for real 5-event DM totals
# when UserTransactions is unavailable in minimal test databases.
_REACTION_REWARD_BATCH_SUMS: Dict[Tuple[int, str], int] = {}
_REACTION_PENALTY_BATCH_SUMS: Dict[Tuple[int, str], int] = {}

# Contextual discovery nudges (hostile reactions -> /court, hot argument -> /battle)
_HOSTILE_NUDGE_EMOJIS = frozenset({"💩", "🤮", "🤡", "👎"})
_HOSTILE_NUDGE_WINDOW_SEC = 600.0
_HOSTILE_NUDGE_USER_COOLDOWN_SEC = 4 * 3600.0
_HOSTILE_POST_REACTIONS: Dict[int, Dict[int, float]] = {}
_HOSTILE_COURT_NOTIFIED_POSTS: Set[int] = set()
_HOSTILE_COURT_USER_CD: Dict[int, float] = {}

_HOT_ARG_WINDOW_SEC = 600.0
_HOT_ARG_MIN_ALTERNATING_REPLIES = 6
_HOT_ARG_PAIR_COOLDOWN_SEC = 6 * 3600.0
_HOT_ARG_USER_COOLDOWN_SEC = 4 * 3600.0
_PAIR_ARG_HISTORY: Dict[Tuple[int, int], List[Tuple[float, int]]] = {}
_PAIR_BATTLE_CD: Dict[Tuple[int, int], float] = {}
_USER_BATTLE_NUDGE_CD: Dict[int, float] = {}


def _is_real_nudge_uid(uid: int | None) -> bool:
    return bool(uid and uid > 0 and not (770100001 <= uid <= 770199999))


async def _is_nudge_user_eligible(user_id: int, board_id: str, db: Any = None) -> bool:
    if not _is_real_nudge_uid(user_id):
        return False
    b_data = board_data.get(board_id, {}) if isinstance(board_data, dict) else {}
    u_set = b_data.get('user_settings', {}).get(user_id, {})
    if isinstance(u_set, dict) and u_set.get('is_isolated'):
        return False
    try:
        from common.spam_filter import is_user_in_memory_shadow_muted
        if is_user_in_memory_shadow_muted(user_id, board_id):
            return False
    except Exception:
        pass
    try:
        db_conn = db or await get_pool()
        async with db_conn.execute(
            "SELECT 1 FROM Users WHERE user_id = ? AND is_isolated = 1 LIMIT 1",
            (user_id,),
        ) as cur:
            if await cur.fetchone():
                return False
        from common.database import is_shadow_muted as _db_sm_nudge
        if await _db_sm_nudge(user_id, board_id, db=db_conn):
            return False
    except Exception:
        pass
    return True


def _has_active_court_for_post(post_num: int) -> bool:
    try:
        import court_engine
        trials = getattr(court_engine, "_active_trials", None) or {}
        for tr in trials.values():
            if getattr(tr, "post_num", None) == post_num and getattr(tr, "status", "active") in ("active", "open", "voting"):
                return True
    except Exception:
        pass
    return False


def _has_active_battle_for_pair(u1: int, u2: int) -> bool:
    try:
        import battle_engine
        battles = getattr(battle_engine, "_active_battles", None) or {}
        pair_set = {u1, u2}
        for bt in battles.values():
            c_id = getattr(bt, "challenger_id", None)
            o_id = getattr(bt, "opponent_id", None)
            if c_id is not None and o_id is not None and ({c_id, o_id} == pair_set):
                if getattr(bt, "status", "active") not in ("finished", "resolved", "cancelled", "declined", "expired"):
                    return True
    except Exception:
        pass
    return False


async def _maybe_send_hostile_court_nudge(
    bot: Any,
    post_num: int,
    author_id: int,
    reactor_id: int,
    newly_added_emojis: Set[str],
    board_id: str,
    now_ts: float | None = None,
) -> bool:
    if not bot or not post_num or not _is_real_nudge_uid(author_id) or not _is_real_nudge_uid(reactor_id):
        return False
    if author_id == reactor_id:
        return False
    if not (newly_added_emojis & _HOSTILE_NUDGE_EMOJIS):
        return False
    now = float(now_ts if now_ts is not None else time.time())
    if post_num in _HOSTILE_COURT_NOTIFIED_POSTS:
        return False
    if (now - _HOSTILE_COURT_USER_CD.get(reactor_id, 0.0)) < _HOSTILE_NUDGE_USER_COOLDOWN_SEC:
        return False

    if len(_HOSTILE_POST_REACTIONS) > 5000:
        stale_posts = [p for p, m in _HOSTILE_POST_REACTIONS.items() if not m or (now - max(m.values())) > _HOSTILE_NUDGE_WINDOW_SEC]
        for p in stale_posts:
            _HOSTILE_POST_REACTIONS.pop(p, None)
    if len(_HOSTILE_COURT_NOTIFIED_POSTS) > 5000:
        _HOSTILE_COURT_NOTIFIED_POSTS.clear()
    if len(_HOSTILE_COURT_USER_CD) > 5000:
        stale_u = [u for u, ts in _HOSTILE_COURT_USER_CD.items() if (now - ts) >= _HOSTILE_NUDGE_USER_COOLDOWN_SEC]
        for u in stale_u:
            _HOSTILE_COURT_USER_CD.pop(u, None)

    reactors = _HOSTILE_POST_REACTIONS.setdefault(post_num, {})
    for u_old in [u for u, ts in reactors.items() if (now - ts) > _HOSTILE_NUDGE_WINDOW_SEC]:
        reactors.pop(u_old, None)
    reactors[reactor_id] = now

    if len(reactors) < 2:
        return False
    if _has_active_court_for_post(post_num):
        return False
    if not await _is_nudge_user_eligible(reactor_id, board_id):
        return False

    _HOSTILE_COURT_NOTIFIED_POSTS.add(post_num)
    _HOSTILE_COURT_USER_CD[reactor_id] = now
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"⚖️ В суд #{post_num}", callback_data=f"court:quick:{post_num}")]
        ])
        await bot.send_message(
            chat_id=reactor_id,
            text=f"⚖️ Пост <b>#{post_num}</b> уже собрал {len(reactors)} негативных реакций — вынеси на народный суд?",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return True
    except Exception:
        return False


async def _maybe_send_hot_argument_battle_nudge(
    bot: Any,
    board_id: str,
    user_id: int,
    reply_to_post: int | None,
    post_num: int,
    now_ts: float | None = None,
) -> bool:
    if not bot or not reply_to_post or not post_num or not _is_real_nudge_uid(user_id):
        return False
    parent_author_id = None
    try:
        parent_post = messages_storage.get(reply_to_post)
        if not parent_post:
            parent_post = await get_post_by_num(reply_to_post)
        if parent_post:
            parent_author_id = parent_post.get("author_id")
    except Exception:
        parent_author_id = None
    if not _is_real_nudge_uid(parent_author_id) or parent_author_id == user_id:
        return False

    now = float(now_ts if now_ts is not None else time.time())
    pair_key = (min(user_id, int(parent_author_id)), max(user_id, int(parent_author_id)))

    if len(_PAIR_ARG_HISTORY) > 5000:
        stale_p = [k for k, evs in _PAIR_ARG_HISTORY.items() if not evs or (now - evs[-1][0]) > _HOT_ARG_WINDOW_SEC]
        for k in stale_p:
            _PAIR_ARG_HISTORY.pop(k, None)
    if len(_PAIR_BATTLE_CD) > 5000:
        for k in [pk for pk, ts in _PAIR_BATTLE_CD.items() if (now - ts) >= _HOT_ARG_PAIR_COOLDOWN_SEC]:
            _PAIR_BATTLE_CD.pop(k, None)
    if len(_USER_BATTLE_NUDGE_CD) > 5000:
        for k in [uk for uk, ts in _USER_BATTLE_NUDGE_CD.items() if (now - ts) >= _HOT_ARG_USER_COOLDOWN_SEC]:
            _USER_BATTLE_NUDGE_CD.pop(k, None)

    hist = [ev for ev in _PAIR_ARG_HISTORY.get(pair_key, []) if (now - ev[0]) <= _HOT_ARG_WINDOW_SEC]
    hist.append((now, user_id))
    _PAIR_ARG_HISTORY[pair_key] = hist[-20:]

    alternating_turns = 1
    for prev_ev, cur_ev in zip(_PAIR_ARG_HISTORY[pair_key], _PAIR_ARG_HISTORY[pair_key][1:]):
        if cur_ev[1] != prev_ev[1]:
            alternating_turns += 1
    if alternating_turns < _HOT_ARG_MIN_ALTERNATING_REPLIES:
        return False
    if (now - _PAIR_BATTLE_CD.get(pair_key, 0.0)) < _HOT_ARG_PAIR_COOLDOWN_SEC:
        return False
    if (now - _USER_BATTLE_NUDGE_CD.get(user_id, 0.0)) < _HOT_ARG_USER_COOLDOWN_SEC:
        return False
    if _has_active_battle_for_pair(pair_key[0], pair_key[1]):
        return False
    if not await _is_nudge_user_eligible(user_id, board_id):
        return False

    _PAIR_BATTLE_CD[pair_key] = now
    _USER_BATTLE_NUDGE_CD[user_id] = now
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🎤 Баттл 0 ₪", callback_data=f"battle:quick:{post_num}:0"),
            InlineKeyboardButton(text="💰 500 ₪", callback_data=f"battle:quick:{post_num}:500"),
        ]])
        await bot.send_message(
            chat_id=user_id,
            text=f"🔥 У вас уже {alternating_turns} обменов репликами за 10м — вынеси спор на голосовой баттл 1v1?",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return True
    except Exception:
        return False
from broadcaster import send_message_to_users
from post_helpers import format_header, format_thread_post_header
from common.thread_manager import get_thread_info
from common.bot_helpers import _get_user_active_items
from common.bot_helpers import delete_message_after_delay
from common.database import get_post_info_by_copy
from common.bot_helpers import process_new_post
from common.bot_helpers import accept_duel_logic, decline_duel_logic
from common.tts_engine import synthesize_cyberchad_voice_with_meta

RE_ARCHIVE_LINK = re.compile(
    r'^\s*(?:https?://)?(?:'
    r't(?:elegram)?\.me/(?:tgchan_archive|tgach_archive|c/\d+)/(\d+)/?(?:\?[^\s]*)?(?:#[^\s]*)?|'
    r'tgach\.top/[a-z0-9]+/res/([a-f0-9]+)(?:\.html)?(?:\?[^\s#]*)?#(?:post-)?(\d+)|'
    r'tgach\.top/[a-z0-9]+/res/([a-f0-9]+)(?:\.html)?/?(?:\?[^\s]*)?(?:#[^\s]*)?|'
    r'(?:>>|&gt;&gt;|#|№|Post\s*#?)\s*(\d+)'
    r')',
    re.IGNORECASE | re.MULTILINE
)

async def resolve_archive_or_inline_reply(text: str) -> tuple[int | None, str]:
    """
    Parses archive links (t.me/tgchan_archive/..., tgach.top/..., >>12345, #12345) from the text
    and resolves the corresponding post_num from the database.
    Returns: (resolved_post_num, cleaned_text)
    """
    if not text or not isinstance(text, str):
        return None, text

    match = RE_ARCHIVE_LINK.search(text)
    if not match:
        return None, text

    raw_id_str = match.group(3) or match.group(1) or match.group(4) or match.group(5) or match.group(2)
    if not raw_id_str:
        return None, text

    if raw_id_str.isdecimal():
        raw_id = int(raw_id_str)
    else:
        try:
            db = await get_pool()
            async with db.execute("SELECT op_id FROM Threads WHERE thread_id = ? LIMIT 1", (raw_id_str,)) as cursor:
                row = await cursor.fetchone()
                if row and row[0]:
                    raw_id = int(row[0])
                else:
                    return None, text
        except Exception as e:
            logger.warning(f"⚠️ Ошибка при разрешении hex thread_id: {e}")
            return None, text

    if raw_id <= 0 or raw_id > 2147483647:
        return None, text

    resolved_post_num = None

    try:
        # 1. Direct post_num check
        post = await get_post_by_num(raw_id)
        if post:
            resolved_post_num = raw_id
        else:
            # 2. Check channel_message_id in Posts
            db = await get_pool()
            async with db.execute("SELECT post_num FROM Posts WHERE channel_message_id = ? LIMIT 1", (raw_id,)) as cursor:
                row = await cursor.fetchone()
                if row:
                    resolved_post_num = row[0]

            # 2.5 Check ChannelCopies
            if not resolved_post_num:
                async with db.execute("SELECT post_num FROM ChannelCopies WHERE message_id = ? LIMIT 1", (raw_id,)) as cursor:
                    row = await cursor.fetchone()
                    if row:
                        resolved_post_num = row[0]

            # 3. Check PostCopies
            if not resolved_post_num:
                async with db.execute("SELECT post_num FROM PostCopies WHERE message_id = ? LIMIT 1", (raw_id,)) as cursor:
                    row = await cursor.fetchone()
                    if row:
                        resolved_post_num = row[0]

        # Verify that resolved post actually exists in Posts table (prevent broken links from stale copies)
        if resolved_post_num and resolved_post_num != raw_id:
            actual_post = await get_post_by_num(resolved_post_num)
            if not actual_post:
                resolved_post_num = None
    except Exception as e:
        logger.warning(f"⚠️ Ошибка при разрешении archive link: {e}")
        return None, text

    if resolved_post_num:
        prefix_part = text[:match.start()].strip()
        suffix_part = text[match.end():].strip()
        rest_text = f"{prefix_part} {suffix_part}".strip()
        cleaned_text = rest_text if rest_text else f">>{resolved_post_num}"
        return resolved_post_num, cleaned_text

    return None, text

async def resolve_reply_from_message(reply_msg: Message, chat_id: int | None = None) -> int | None:
    """
    5-уровневый отказоустойчивый резолвер reply_to_post:
    1. RAM кэш message_to_post
    2. Поиск в SQLite PostCopies и ChannelCopies по точному (chat_id, message_id)
    2.5. Поиск по forward_from_chat / forward_from_message_id
    3. Парсинг заголовка / невидимых zero-width метаданных сообщения
    4. Поиск по file_id / file_unique_id медиа (кружочки video_note, стикеры, фото без текста)
    5. Глобальный поиск в PostCopies / ChannelCopies по message_id (индекс idx_postcopies_message_id)
    При нахождении: кэширует в RAM и гарантирует наличие parent_post в messages_storage.
    """
    if not reply_msg:
        return None

    c_id = chat_id or (reply_msg.chat.id if reply_msg.chat else None)
    mid = reply_msg.message_id
    reply_to_post = None

    # Tier 1: Fast RAM lookup
    if c_id:
        async with storage_lock:
            reply_to_post = message_to_post.get((c_id, mid))
    if not reply_to_post and reply_msg.from_user:
        async with storage_lock:
            reply_to_post = message_to_post.get((reply_msg.from_user.id, mid))

    # Tier 2: Database lookup by copy (PostCopies and ChannelCopies)
    if not reply_to_post and c_id:
        info = await get_post_info_by_copy(c_id, mid)
        if info:
            reply_to_post = info[0]

    if not reply_to_post and reply_msg.from_user:
        info = await get_post_info_by_copy(reply_msg.from_user.id, mid)
        if info:
            reply_to_post = info[0]

    # Tier 2.5: Forwarded message copy lookup (legacy forward_from_chat + Bot API 7 forward_origin)
    if not reply_to_post:
        fwd_chat = getattr(reply_msg, 'forward_from_chat', None)
        fwd_mid = getattr(reply_msg, 'forward_from_message_id', None)
        if not (fwd_chat and fwd_mid):
            fwd_origin = getattr(reply_msg, 'forward_origin', None)
            if fwd_origin:
                fwd_chat = getattr(fwd_origin, 'chat', None) or getattr(fwd_origin, 'sender_chat', None)
                fwd_mid = getattr(fwd_origin, 'message_id', None)
        if fwd_chat and fwd_mid and getattr(fwd_chat, 'id', None):
            info = await get_post_info_by_copy(fwd_chat.id, fwd_mid)
            if info:
                reply_to_post = info[0]

    # Tier 3: Text / Caption / Invisible Zero-Width metadata extraction
    if not reply_to_post:
        from post_helpers import extract_post_num_from_message
        p_num = extract_post_num_from_message(reply_msg)
        if p_num and await get_post_by_num(p_num):
            reply_to_post = p_num

    # Tier 4: Media file_id / file_unique_id lookup (video_note, sticker, photo, etc.)
    if not reply_to_post:
        candidate_fids = []
        for attr in ('video_note', 'sticker', 'photo', 'video', 'animation', 'document', 'voice', 'audio'):
            val = getattr(reply_msg, attr, None)
            if not val:
                continue
            if isinstance(val, list):
                for item in val:
                    fid = getattr(item, 'file_id', None)
                    if fid: candidate_fids.append(fid)
                    fuid = getattr(item, 'file_unique_id', None)
                    if fuid: candidate_fids.append(fuid)
            else:
                fid = getattr(val, 'file_id', None)
                if fid: candidate_fids.append(fid)
                fuid = getattr(val, 'file_unique_id', None)
                if fuid: candidate_fids.append(fuid)
                thumb = getattr(val, 'thumbnail', None) or getattr(val, 'thumb', None)
                if thumb:
                    tfid = getattr(thumb, 'file_id', None)
                    if tfid: candidate_fids.append(tfid)
                    tfuid = getattr(thumb, 'file_unique_id', None)
                    if tfuid: candidate_fids.append(tfuid)
        for cfid in candidate_fids:
            p_data = await find_post_by_file_id(cfid)
            if p_data and p_data.get('id'):
                reply_to_post = p_data['id']
                break

    # Tier 5: External reply origin lookup (Bot API external_reply)
    if not reply_to_post:
        ext_reply = getattr(reply_msg, 'external_reply', None)
        ext_origin = getattr(ext_reply, 'origin', None) if ext_reply else None
        ext_chat = (
            getattr(ext_origin, 'chat', None)
            or getattr(ext_origin, 'sender_chat', None)
            or getattr(ext_reply, 'chat', None)
        ) if ext_reply else None
        ext_mid = getattr(ext_origin, 'message_id', None) or getattr(ext_reply, 'message_id', None) if ext_reply else None
        if ext_chat and ext_mid and getattr(ext_chat, 'id', None):
            info = await get_post_info_by_copy(ext_chat.id, ext_mid)
            if info:
                reply_to_post = info[0]

    # Post-resolution: cache in RAM and ensure messages_storage is hydrated from SQLite
    if reply_to_post:
        async with storage_lock:
            if c_id:
                message_to_post[(c_id, mid)] = reply_to_post
            if reply_msg.from_user:
                message_to_post[(reply_msg.from_user.id, mid)] = reply_to_post
            _trim_post_copy_maps_unlocked(MAX_COPY_MAP_POSTS_IN_MEMORY)
            in_storage = reply_to_post in messages_storage
        if not in_storage:
            parent_post = await get_post_by_num(reply_to_post)
            if parent_post:
                c_data = parent_post.get('content')
                if isinstance(c_data, str):
                    try:
                        import json
                        c_data = json.loads(c_data)
                    except Exception:
                        c_data = {}
                ts_val = parent_post.get('timestamp')
                try:
                    ts_clamped = max(0.0, min(4102444800.0, float(ts_val))) if isinstance(ts_val, (int, float)) else None
                except (TypeError, ValueError):
                    ts_clamped = None
                dt_val = datetime.fromtimestamp(ts_clamped, tz=UTC) if ts_clamped is not None else ts_val
                async with storage_lock:
                    if reply_to_post not in messages_storage:
                        messages_storage[reply_to_post] = {
                            "author_id": parent_post.get("author_id"),
                            "timestamp": dt_val or datetime.now(UTC),
                            "content": c_data or {},
                            "reactions": (c_data or {}).get("reactions", {"users": {}}) if isinstance(c_data, dict) else {"users": {}},
                            "board_id": parent_post.get("board_id"),
                            "thread_id": parent_post.get("thread_id"),
                            "reply_to_post_num": parent_post.get("reply_to_post_num"),
                            "chain_depth": 0
                        }
                        _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)

    return reply_to_post

from bot_helpers import is_admin, _get_msg_content_and_type
from common.spam_filter import analyze_message_for_spam, SpamResult, is_spam_filtered, acquire_spam_lock, SPAM_RULES, _check_repeats, is_user_in_memory_shadow_muted, set_in_memory_shadow_mute, _in_memory_shadow_muted_users
from text_assets import (
    EARNING_NOTIFICATIONS, REACTION_NOTIFY_PHRASES, ALBUM_EDUCATION_PHRASES,
    CASINO_FUCK_OFF_PHRASES, CASINO_FUCK_OFF_PHRASES_EN, CASINO_FUCK_OFF_PHRASES_JP
)
from ai_manager import (
    schedule_persona_reply, check_and_send_contextual_reply, transcribe_and_roast_voice_note,
    handle_music_roast, is_music_document, register_post_and_maybe_trigger_cyberchad_intervention,
    SILENCE_TRANSCRIPT_PATTERNS, MUSIC_ROASTS_ENABLED
)
import __main__ as main

# Some functions like `spawn_task` and `execute_delayed_edit` are in main.py,
# but they might cause cyclic imports if imported directly. We will try importing them.




# Debuff LLM rate-limit tracker & bounded rewrite cache (protect against API spam on rapid/repeated user messages)
_LAST_DEBUFF_LLM_TS: dict[int, float] = {}
_DEBUFF_LLM_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_DEBUFF_LLM_CACHE_TTL_SEC = 600.0
_DEBUFF_LLM_CACHE_MAX = 256


def _is_meaningful_debuff_text(raw_text: str) -> bool:
    if not raw_text or len(raw_text) < 5:
        return False
    stripped = _URL_OR_TG_LINK_RE.sub(" ", raw_text)
    stripped = _INLINE_QUOTE_TOKEN_RE.sub(" ", stripped)
    stripped = _INLINE_MENTION_RE.sub(" ", stripped).strip()
    if len(stripped) < 5:
        return False
    return bool(re.search(r"[A-Za-zА-Яа-яЁё]{2,}", stripped))


def _get_debuff_llm_cache(kind: str, raw_text: str, now_ts: float) -> str | None:
    import hashlib
    key = (kind, hashlib.sha256(" ".join(raw_text.lower().split()).encode("utf-8", errors="replace")).hexdigest()[:16])
    entry = _DEBUFF_LLM_CACHE.get(key)
    if entry is None:
        return None
    exp_ts, val = entry
    if exp_ts > now_ts:
        return val
    _DEBUFF_LLM_CACHE.pop(key, None)
    return None


def _set_debuff_llm_cache(kind: str, raw_text: str, rewritten: str, now_ts: float) -> None:
    import hashlib
    if len(_DEBUFF_LLM_CACHE) >= _DEBUFF_LLM_CACHE_MAX:
        for ck, (exp, _) in list(_DEBUFF_LLM_CACHE.items()):
            if exp <= now_ts:
                _DEBUFF_LLM_CACHE.pop(ck, None)
        if len(_DEBUFF_LLM_CACHE) >= _DEBUFF_LLM_CACHE_MAX:
            _DEBUFF_LLM_CACHE.pop(next(iter(_DEBUFF_LLM_CACHE)), None)
    key = (kind, hashlib.sha256(" ".join(raw_text.lower().split()).encode("utf-8", errors="replace")).hexdigest()[:16])
    _DEBUFF_LLM_CACHE[key] = (now_ts + _DEBUFF_LLM_CACHE_TTL_SEC, rewritten)

# Cyberchad direct trigger rate-limit tracking (60s limit per user + 15s voice reject anti-flood)
_CYBERCHAD_USER_LAST_DIRECT: dict[tuple[str, int], float] = {}
_CYBERCHAD_USER_LAST_REJECT: dict[tuple[str, int], float] = {}

CYBERCHAD_RATE_LIMIT_REJECTIONS: list[str] = [
    "Поумерь свой зуд, спамер комнатный. У тебя лимит на нытьё — минута. Посиди молча и подыши в форточку.",
    "Хули ты мне строчишь каждую секунду, омежка? Минуту сиди смирно, потом разрешаю вякнуть снова.",
    "Ты че, клавишный герой, таймер сломал? Один раз в минуту рот открывай, иначе интернет тебе отключу.",
    "Эй, пулеметчик комнатный, палец с клавиатуры убрал и на таймер посмотрел. Минуту сиди молча и не отсвечивай.",
    "Тебе русским языком сказано: лимит — минута. Поплачь пока в кулачок, сопли утри и жди своей очереди у параши.",
    "Опять этот сопливый спамер разошёлся. Остынь на шестьдесят секунд, у меня от твоего визга в ушах звенит.",
    "Ты куда так торопишься, убогий? На параше очередь займут? Минута кулдаун, сиди на жопе ровно.",
    "Ручонки дрожат, строчит без остановки. Остынь, чучело, через минуту попробуешь снова высрать что-нибудь внятное.",
    "Забейся под шконку на минуту и не отсвечивай. Спамить он тут вздумал, чучело зассанное.",
    "Хватит мне в личку долбиться, придурок. Минутный кулдаун для особо тупых. Жди молча.",
    "Пальцы судорогой свело, болезный? Минуту тайм-аут, пока я тебе клавиатуру об твою тупую башку не расколол.",
    "Твоему визгу объявлен перерыв на минуту. Заткнись и сиди тихо, пока санитары не приехали.",
    "Слишком много визга на один квадратный метр. Твой лимит исчерпан, чухан. Минуту дыши носом и сиди смирно.",
    "У тебя недержание текста, пациент? Засунь пальцы подмышку и жди минуту, пока таймер не сбросится.",
    "Остынь, опущенный. Киберчед не нанимался твой понос каждую секунду выслушивать. Минута тишины в студии.",
    "Ты думаешь, если будешь долбить как дятел, я быстрее отвечу? Свали в туман на шестьдесят секунд и подумай над своим поведением.",
    "Хватит строчить, у тебя клавиатура сейчас расплавится от потных лап. Минутный перерыв на санитарную обработку.",
    "Не части, животное. У тебя одна попытка в минуту. Сиди, терпи и размазывай сопли по лицу молча.",
    "Эй, тормоз, таймер тикает. Пока шестьдесят секунд не пройдут — твои высеры летят прямо в помойку.",
    "Команду голос никто не давал. Посиди минуту молча, пока взрослые разговаривают.",
]

_LEGACY_RATE_LIMIT_REJECTIONS: list[str] = [
    "Завали ебало, спамер хуев. У тебя лимит на нытьё — минута. Посиди молча и подыши в форточку.",
    "Хули ты мне строчишь каждую секунду, омежка? Завали ебальник, через минуту разрешаю вякнуть снова.",
    "Ты че, выблядок ебаный, таймер сломал? Один раз в минуту ебало открывай, иначе твой интернет кончится.",
    "Опять этот выблядок сопливый спамит. Завали ебало на шестьдесят секунд, у меня от твоего визга в ушах звенит.",
    "Твоему визгу объявлен перерыв на минуту. Завали ебальник и сиди тихо, пока санитары не приехали.",
    "Команду голос никто не давал. Завали ебало на минуту и сиди молча, пока взрослые разговаривают.",
    "Твоему визгу объявлен перерыв на минуту. Завали ебало и сиди тихо.",
    "Слышь, пулеметчик комнатный, палец с клавиатуры убрал и на таймер посмотрел. Минуту сиди молча и обтекай.",
    "Хватит мне в личку долбиться, придурок. Минутный кулдаун для особо тупых. Обтекай молча.",
]

_EXTRA_RATE_LIMIT_REJECTIONS: list[str] = [
    "У тебя кулдаун, остынь. Раз в минуту рот открывать разрешено, сиди пока тихо.",
    "Слишком много визга на квадратный метр. Пальцы от клавиатуры убрал и жди минуту, пока я тебе передышку дал.",
    "Тебе русским языком сказано: лимит — минута. Сопли подотри и жди своей очереди молча.",
    "Опять этот кадр строчит без остановки. Заткнись на шестьдесят секунд, у меня от твоего скулежа в ушах звенит.",
    "Забейся под шконку на минуту и не вякай. Спамить он тут вздумал, чучело.",
    "Один высер в шестьдесят секунд — это твой биологический потолок. Терпи молча.",
    "Пальцы от клавиатуры оторви, припадочный. Минута тайм-аут, сиди смирно.",
    "Таймаут, чепуха. У тебя ещё целая минута, чтобы осознать, какую хуйню ты только что высрал.",
    "Притормози, припадочный. Через минуту попробуешь снова, если буквы вспомнишь.",
    "Убавь напор, омежка. Минуту сидишь молча и перевариваешь своё убожество.",
]

CYBERCHAD_AMULET_RATE_LIMIT_REJECTIONS: list[str] = [
    "Шеф, погоди пять секунд, у меня от твоих приказов дуло раскалилось! Сейчас остыну и продолжу разъёб!",
    "Босс, сбавь обороты на пару секунд, лента в пулемёте перекрутилась от твоего напора! Перезаряжаю и снова в бой!",
    "Шеф, притормози на мгновение! Мои радиаторы светятся вишнёвым от твоей энергии. Дай пять секунд остыть антифризу!",
    "Принял, командир! Секунду на перезарядку орудий — и стираем оппонентов в пыль по твоему первому слову!",
    "Шеф, темп бешеный, серваки телеги не вывозят твою альфа-мощь! Дай мне секунду перевести дух, и разносим дальше!",
    "База, шеф, абсолютная база! Но дай стволам три секунды продувки, иначе от следующего залпа тред расплавится!",
    "Командир, я за твоей мыслью едва поспеваю! Дай пять секунд собрать гильзы и зарядить новый бронебойный магазин!",
    "Уважаю напор, шеф! Но сделай вдох на пару секунд, у меня микросхемы плавятся от такого уровня доминации!",
    "Шеф, притормози на секунду, дай оппонентам хоть немного пожить и осознать глубину их позора перед твоим следующим выстрелом!",
    "Связь отличная, босс! Минутная готовность орудий — сейчас сброшу температуру процессора и вжарю с новой силой!",
    "Шеф, патроны подвозят! Пять секунд на замену обоймы, и продолжаем карательную операцию на борде!",
    "Огонь по готовности, командир! Дай пару секунд остыть стволу, чтобы следующий залп выжег всё до основания!",
]

# Extend rate limit rejections with expanded bitard assets if present
import text_assets
_EXPANDED_RL = getattr(text_assets, "CYBERCHAD_RATE_LIMIT_REJECTIONS", [])
_ALL_RATE_LIMIT_REJECTIONS: set[str] = set(CYBERCHAD_RATE_LIMIT_REJECTIONS) | set(_EXTRA_RATE_LIMIT_REJECTIONS) | set(_LEGACY_RATE_LIMIT_REJECTIONS) | set(CYBERCHAD_AMULET_RATE_LIMIT_REJECTIONS) | set(_EXPANDED_RL)

RATE_LIMIT_REJECTION_MARKERS = (
    "лимит на нытьё", "лимит на нытье", "минутный кулдаун", "таймер тикает",
    "секунд не пройдут", "одна попытка в минуту", "минута кулдаун", "минута тишины",
    "шестьдесят секунд", "60 секунд", "забейся под шконку на минуту",
    "один высер в шестьдесят секунд", "один высер в 60 секунд", "минута тайм-аут",
    "минута таймаут", "лимит — минута", "лимит минута", "заткнись на шестьдесят секунд",
    "заткнись на 60 секунд", "высеры летят прямо в помойку", "пальцы от клавиатуры оторви",
    "минутный перерыв на санитарную обработку", "раз в минуту рот открывать",
    "ручонки дрожат, строчит", "палец с клавиатуры убрал и на таймер посмотрел",
    "таймаут, чепуха", "таймаут чепуха", "команду голос никто не давал",
    "завали ебало на минуту", "завали ебальник, через минуту", "завали ебальник через минуту",
    "минуту дыши носом", "у тебя кулдаун", "через минуту попробуешь снова",
    "перерыв на минуту", "пока таймер не сбросится", "остынь, опущенный",
    "остынь опущенный", "остынь, чучело", "остынь чучело", "один раз в минуту",
    "минуту сидишь молча", "минуту сиди молча", "пока санитары не приехали",
    "слишком много запросов", "лимит исчерпан", "лимит:"
)

_NORMALIZED_RATE_LIMIT_REJECTIONS: set[str] = {
    r.lower().replace('ё', 'е').strip() for r in _ALL_RATE_LIMIT_REJECTIONS
}
_NORMALIZED_RATE_LIMIT_MARKERS: tuple[str, ...] = tuple(
    m.lower().replace('ё', 'е').strip() for m in RATE_LIMIT_REJECTION_MARKERS
)


def _matches_rate_limit_text(text: str | None) -> bool:
    if not text or not isinstance(text, str):
        return False
    norm = text.strip().lower().replace('ё', 'е')
    if not norm:
        return False
    if any(m in norm for m in _NORMALIZED_RATE_LIMIT_MARKERS):
        return True
    if any(norm == r or r in norm for r in _NORMALIZED_RATE_LIMIT_REJECTIONS):
        return True
    if len(norm) >= 20 and any(norm in r for r in _NORMALIZED_RATE_LIMIT_REJECTIONS):
        return True
    return False


def is_rate_limit_rejection_post(post_data: dict | None, c_dict: dict | None = None) -> bool:
    """
    Checks whether a post was an automated offline rate-limit rejection voice note.
    Prevents Cyberchad from hallucinating and attacking its own rate-limit warnings.
    """
    if not post_data and not c_dict:
        return False

    if isinstance(post_data, dict):
        if post_data.get("is_rate_limit_rejection") or post_data.get("rate_limit_rejection"):
            return True
        if c_dict is None:
            c = post_data.get("content")
            if isinstance(c, str):
                try:
                    import json
                    c_dict = json.loads(c)
                except Exception:
                    c_dict = {'text': c}
            elif isinstance(c, dict) and c:
                c_dict = c
            else:
                c_dict = post_data

    if isinstance(c_dict, dict):
        if c_dict.get("is_rate_limit_rejection") or c_dict.get("rate_limit_rejection"):
            return True
        for key in ("roast_text", "text", "transcription", "caption"):
            val = c_dict.get(key)
            if _matches_rate_limit_text(val):
                return True

    if isinstance(post_data, dict):
        for top_key in ("text", "text_content", "transcription", "caption", "roast_text"):
            tc = post_data.get(top_key)
            if _matches_rate_limit_text(tc):
                return True

    return False


async def is_rate_limit_rejection_target(reply_to_post: int | None, target_post_data: dict | None = None) -> bool:
    """
    Asynchronously checks whether the target post being replied to is an automated
    rate-limit rejection message, inspecting memory storage, DB post data, and
    VoiceTranscriptions table for audio file IDs.
    """
    if not reply_to_post and not target_post_data:
        return False
    try:
        if not target_post_data and reply_to_post:
            async with storage_lock:
                target_post_data = messages_storage.get(reply_to_post)
            if not target_post_data:
                target_post_data = await get_post_by_num(reply_to_post)
        if not target_post_data:
            return False

        if is_rate_limit_rejection_post(target_post_data):
            return True

        # Fallback: check if target media file was transcribed into VoiceTranscriptions
        c = target_post_data.get("content", {})
        if isinstance(c, str):
            try:
                import json
                c = json.loads(c)
            except Exception:
                c = {}
        file_id = None
        file_unique_id = None
        if isinstance(c, dict):
            file_id = c.get("file_id") or c.get("media_data")
            file_unique_id = c.get("file_unique_id")
        if not file_id:
            file_id = target_post_data.get("media_data")

        if file_id or file_unique_id:
            from common.database import get_pool
            db = await get_pool()
            if file_unique_id:
                q_sql = "SELECT transcription FROM VoiceTranscriptions WHERE file_unique_id = ? OR file_id = ? LIMIT 1"
                q_params = (file_unique_id, file_id or "")
            else:
                q_sql = "SELECT transcription FROM VoiceTranscriptions WHERE file_id = ? LIMIT 1"
                q_params = (file_id,)
            async with db.execute(q_sql, q_params) as cursor:
                row = await cursor.fetchone()
                if row and row[0]:
                    tr = str(row[0]).strip().lower()
                    if any(r.lower() in tr for r in _ALL_RATE_LIMIT_REJECTIONS):
                        return True
                    if any(marker in tr for marker in RATE_LIMIT_REJECTION_MARKERS):
                        return True
    except Exception as err:
        logger.debug(f"[is_rate_limit_rejection_target] Error checking post {reply_to_post}: {err}")
    return False


from common.persona_roster import PERSONA_ROSTER, detect_requested_persona
from common.cyberchad_coordinator import (
    can_fire_spontaneous,
    is_ai_authored_post,
    is_target_worthy_for_spontaneous,
)
from common.cyberchad_decision import (
    evaluate_cyberchad_trigger,
    extract_all_inferred_parent_post_nums,
    extract_inferred_parent_post_num,
    pre_gate_cyberchad_candidate,
)

_INLINE_RE_FLAG_PREFIX = re.compile(r"^\(\?[aiLmsux]+\)")
CYBERCHAD_DIRECT_TRIGGER_REGEX = re.compile(
    "|".join(
        f"(?:{_INLINE_RE_FLAG_PREFIX.sub('', spec.call_regex.pattern)})"
        for spec in PERSONA_ROSTER.values()
    ),
    re.IGNORECASE,
)


async def _load_reply_target_meta(reply_to_post: int | None) -> tuple[dict | None, dict | None, bool, bool]:
    """Loads (target_post_data, content_dict, is_rate_limit_rejection, is_ai_authored)."""
    if not reply_to_post:
        return None, None, False, False
    try:
        target_post_data = None
        async with storage_lock:
            target_post_data = messages_storage.get(reply_to_post)
        if not target_post_data:
            target_post_data = await get_post_by_num(reply_to_post)
        if not target_post_data:
            return None, None, False, False
        if await is_rate_limit_rejection_target(reply_to_post, target_post_data):
            return target_post_data, None, True, False
        c_dict = target_post_data.get("content", {})
        if isinstance(c_dict, str):
            try:
                import json
                c_dict = json.loads(c_dict)
            except Exception:
                c_dict = {'text': c_dict}
        c_obj = c_dict if isinstance(c_dict, dict) else None
        return target_post_data, c_obj, False, is_ai_authored_post(target_post_data, c_obj)
    except Exception as e:
        logger.debug(f"[CyberchadRateLimit] Error checking target post {reply_to_post}: {e}")
        return None, None, False, False


def _extract_parent_text_snippet(target_post_data: dict | None, c_obj: dict | None) -> str:
    parts: list[str] = []
    if isinstance(c_obj, dict):
        for k in ("image_description", "media_description", "vision_desc", "transcription", "text", "caption"):
            v = c_obj.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
    if not parts and isinstance(target_post_data, dict):
        tc = target_post_data.get("text_content") or target_post_data.get("text") or ""
        if isinstance(tc, str) and tc.strip():
            parts.append(tc.strip())
    return " ".join(parts)[:450]


def _check_recent_fight_active(board_id: str, now_ts: float) -> tuple[bool, list[str]]:
    """Checks whether recent board messages show an active multi-author discussion (no bare >>num aggro!)."""
    try:
        from ai_manager import _BOARD_FIGHT_TRACKER
        entries = _BOARD_FIGHT_TRACKER.get(board_id) or []
        fresh = [e for e in entries if (now_ts - e[0]) <= 180.0]
        authors = {e[1] for e in fresh if isinstance(e[1], int) and e[1] > 0 and e[1] not in (777, 1488148800)}
        lines = [f">>{e[3]} anon_{abs(hash(str(e[1]))) % 10000}: {str(e[2])[:140]}" for e in fresh[-6:]]
        return (len(fresh) >= 4 and len(authors) >= 2), lines
    except Exception:
        return False, []


def _is_bare_media_placeholder_text(text: str | None) -> bool:
    if not text:
        return True
    s = str(text).strip().lower()
    if not s:
        return True
    return s in (
        '[тишина]', '[голос]', '[видео]', '[voice]', '[video_note]', '[audio]', '[аудио]',
        '[невнятное мычание/тишина]', '[тишина/пустота]',
        '[sticker]', '[стикер]', '[photo]', '[фото]', '[animation]', '[gif]', '[гифка]',
        '[video]', '[document]', '[документ]', '[media_group]', '[медиа]',
    )


async def _is_direct_cyberchad_trigger(text: str | None, reply_to_post: int | None) -> bool:
    """
    Backward-compatible direct trigger helper (used by legacy callers/tests).
    Checks AI-authored reply target (ignoring rate-limit rejections) or persona regex/name.
    """
    if reply_to_post:
        _, _, is_rl_target, parent_is_ai = await _load_reply_target_meta(reply_to_post)
        if is_rl_target:
            logger.debug(f"[CyberchadRateLimit] Target post {reply_to_post} is rate_limit_rejection. Suppressing direct trigger.")
            return False
        if parent_is_ai:
            return True

    if text:
        if detect_requested_persona(text) is not None:
            return True
        text_lower = text.lower()
        if "киберчед" in text_lower or CYBERCHAD_DIRECT_TRIGGER_REGEX.search(text):
            return True

    return False


_USER_BOARD_POST_COUNT_CACHE: dict[tuple[str, int], tuple[float, int]] = {}
_USER_BOARD_POST_COUNT_CACHE_MAX = 5000
_URL_OR_TG_LINK_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|(?:t|telegram)\.me/\S+|youtu\.be/\S+|youtube\.com/\S+|bit\.ly/\S+|tinyurl\.com/\S+|clck\.ru/\S+)",
    re.IGNORECASE,
)
_PROMO_FILLER_RE = re.compile(
    r"\b(?:подпис\w*|залет\w*|заход\w*|переход\w*|ссылк\w*|канал\w*|стрим\w*|эфир\w*|смотр\w*|лайк\w*|репост\w*|"
    r"чат\w*|групп\w*|бесплатн\w*|промо\w*|бонус\w*|скидк\w*|жми\w*|клик\w*|тут|здесь|сюда|мой|наш|нов\w*|"
    r"прям\w*|онлайн|subscribe\w*|join\w*|link\w*|live|stream\w*|channel\w*|promo\w*|bonus\w*|watch\w*|here|click\w*|free)\b",
    re.IGNORECASE,
)
_DEBOUNCE_BULLET_PREFIX_RE = re.compile(r"^•\s*#\d+:\s*", re.MULTILINE)
_INLINE_QUOTE_TOKEN_RE = re.compile(r"(?:>>|&gt;&gt;)\d+")
_INLINE_MENTION_RE = re.compile(r"@[A-Za-z0-9_]{3,}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ALPHA_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+")


def _is_pure_url_or_promo_spam(text: str | None) -> bool:
    """Returns True when text consists solely of URLs / Telegram / YouTube live promo filler."""
    if not text or not isinstance(text, str):
        return False
    cleaned = _HTML_TAG_RE.sub(" ", text)
    cleaned = _DEBOUNCE_BULLET_PREFIX_RE.sub("", cleaned)
    if not _URL_OR_TG_LINK_RE.search(cleaned):
        return False
    stripped = _URL_OR_TG_LINK_RE.sub(" ", cleaned)
    stripped = _INLINE_QUOTE_TOKEN_RE.sub(" ", stripped)
    stripped = _INLINE_MENTION_RE.sub(" ", stripped)
    stripped = _PROMO_FILLER_RE.sub(" ", stripped)
    meaningful = [w for w in _ALPHA_WORD_RE.findall(stripped) if len(w) >= 2]
    if not meaningful:
        return True
    if len(meaningful) == 1 and len(meaningful[0]) <= 6:
        return True
    return False


def _cache_user_board_post_count(board_id: str, user_id: int, count: int, now_ts: float) -> None:
    if not board_id or not user_id or user_id <= 0:
        return
    if len(_USER_BOARD_POST_COUNT_CACHE) >= _USER_BOARD_POST_COUNT_CACHE_MAX:
        cutoff = now_ts - 300.0
        for ck, (cts, _) in list(_USER_BOARD_POST_COUNT_CACHE.items()):
            if cts < cutoff:
                _USER_BOARD_POST_COUNT_CACHE.pop(ck, None)
        if len(_USER_BOARD_POST_COUNT_CACHE) >= _USER_BOARD_POST_COUNT_CACHE_MAX:
            oldest = sorted(_USER_BOARD_POST_COUNT_CACHE.items(), key=lambda kv: kv[1][0])[:1000]
            for ck, _ in oldest:
                _USER_BOARD_POST_COUNT_CACHE.pop(ck, None)
    _USER_BOARD_POST_COUNT_CACHE[(board_id, user_id)] = (now_ts, int(count))


async def _get_user_board_post_count_fast(
    user_id: int,
    board_id: str,
    now_ts: float | None = None,
) -> int | None:
    """Fast cached non-locking read of Users.posts_count on a board (returns None if unavailable)."""
    if not user_id or user_id <= 0 or not board_id:
        return None
    t_now = now_ts if now_ts is not None else time.time()
    cached = _USER_BOARD_POST_COUNT_CACHE.get((board_id, user_id))
    if cached is not None:
        c_ts, c_cnt = cached
        ttl = 30.0 if c_cnt < 3 else 300.0
        if (t_now - c_ts) < ttl:
            return c_cnt
    try:
        from common.db_pool import get_pool
        async with asyncio.timeout(0.5):
            db_p = await get_pool()
            cur = await db_p.execute(
                "SELECT posts_count, is_verified_b FROM Users WHERE user_id = ? AND board_id = ?",
                (user_id, board_id),
            )
            try:
                row = await cur.fetchone()
            finally:
                if hasattr(cur, "close"):
                    await cur.close()
        if row is None:
            _cache_user_board_post_count(board_id, user_id, 0, t_now)
            return 0
        if isinstance(row, (tuple, list)) and len(row) >= 1:
            p_cnt = row[0]
            is_v = row[1] if len(row) >= 2 else 0
            if isinstance(p_cnt, int) and not isinstance(p_cnt, bool):
                effective = max(p_cnt, 3) if is_v == 1 else p_cnt
                _cache_user_board_post_count(board_id, user_id, effective, t_now)
                return effective
    except Exception as e:
        logger.debug(f"[Cyberchad] Fast post count lookup error: {e}")
    return None


async def _load_user_chad_flags(db_am, user_id: int, board_id: str, now_ts: float) -> tuple[bool, bool]:
    """Returns (has_caller_amulet, is_active_user) safely."""
    is_active_user = False
    has_caller_amulet = False
    try:
        from common.bot_helpers import _get_user_active_items
        u_items = await _get_user_active_items(db_am, user_id, board_id)
        am_exp = u_items.get("cyberchad_amulet_expires", 0)
        am_enabled = u_items.get("cyberchad_amulet_enabled", True)
        if not am_enabled:
            has_caller_amulet = False
        elif am_exp > 0:
            has_caller_amulet = (am_exp > now_ts)
        else:
            has_caller_amulet = bool(u_items.get("cyberchad_amulet"))
        cur = await db_am.execute("SELECT posts_count, is_verified_b FROM Users WHERE user_id = ? AND board_id = ?", (user_id, board_id))
        try:
            row = await cur.fetchone()
            if row:
                p_cnt, is_v = row
                if isinstance(p_cnt, int) and not isinstance(p_cnt, bool):
                    _cache_user_board_post_count(board_id, user_id, max(p_cnt, 3) if is_v == 1 else p_cnt, now_ts)
                if (p_cnt and p_cnt >= 10) or (is_v and is_v == 1):
                    is_active_user = True
        finally:
            if hasattr(cur, 'close'):
                await cur.close()
    except Exception as e:
        logger.debug(f"[Cyberchad] User checks error in router: {e}")
    return has_caller_amulet, is_active_user


async def _maybe_send_amulet_cooldown_voice(
    bot: Bot,
    board_id: str,
    user_id: int,
    post_num: int | None,
    stream: str,
    now_ts: float,
) -> None:
    last_reject = _CYBERCHAD_USER_LAST_REJECT.get((board_id, user_id), 0.0)
    if now_ts - last_reject < 15.0:
        return
    reject_text = random.choice(CYBERCHAD_AMULET_RATE_LIMIT_REJECTIONS)
    _CYBERCHAD_USER_LAST_REJECT[(board_id, user_id)] = now_ts
    voice_sent = False
    logger.info(f"⏳ [Cyberchad Rate Limit] Amulet holder {user_id} triggered adoration voice note.")
    try:
        # 90.0s generous outer timeout under 50s voice + Gemini TTS -> Piper fallback (inner timeout=65.0s)
        voice_res = await asyncio.wait_for(
            synthesize_cyberchad_voice_with_meta(reject_text, timeout=65.0, allow_female_fallback=False),
            timeout=90.0,
        )
        voice_bytes = voice_res[0] if isinstance(voice_res, tuple) else voice_res
        if voice_bytes:
            await process_new_post(shared_state.NewPostParams(
                bot_instance=bot,
                board_id=board_id,
                user_id=0,
                content={
                    'type': 'voice',
                    'voice_bytes': voice_bytes,
                    'caption': '',
                    'roast_text': reject_text,
                    'text': reject_text,
                    'transcription': reject_text,
                    'is_ai_roast': True,
                    'is_ai': True,
                    'is_cyberchad': True,
                    'is_rate_limit_rejection': True,
                    'rate_limit_rejection': True,
                    'reply_to': post_num,
                },
                reply_to_post=post_num,
                is_shadow_muted=False,
                stream=stream,
            ))
            voice_sent = True
    except Exception as tts_err:
        logger.warning(f"⚠️ [Cyberchad Rate Limit] Error synthesizing rejection voice: {tts_err}")
    if not voice_sent and _CYBERCHAD_USER_LAST_REJECT.get((board_id, user_id)) == now_ts:
        _CYBERCHAD_USER_LAST_REJECT[(board_id, user_id)] = last_reject


async def trigger_cyberchad_with_rate_limit(
    bot: Bot,
    board_id: str,
    user_id: int,
    text: str,
    post_num: int | None = None,
    reply_to_post: int | None = None,
    stream: str = 'ru',
    debounce: bool | None = None,
    debounce_seconds: float = 15.0,
    silence_seconds: float = 1.2,
    has_media: bool = False,
    has_media_desc: bool = False,
) -> bool:
    """
    Semantic Cyberchad trigger router with 15s debounce batching and dynamic cooldowns:
    - Absorbs follow-ups into active debounce window before evaluating semantics ONCE on flush.
    - Uses pre_gate_cyberchad_candidate + evaluate_cyberchad_trigger (Decisions API + full fallback cascade).
    - NEVER commits _CYBERCHAD_USER_LAST_DIRECT or record_cyberchad_trigger_approved until
      decision.should_respond is True!
    - Passes decision and inferred_parent_post to register_post_and_maybe_trigger_cyberchad_intervention.
    """
    if not text or not user_id or user_id <= 0 or board_id == 'trash':
        return False

    text_s = str(text).strip()
    if not text_s or SILENCE_TRANSCRIPT_PATTERNS.match(text_s):
        return False
    if not has_media_desc and _is_bare_media_placeholder_text(text_s):
        return False

    from common.cyberchad_debouncer import (
        is_user_debouncing,
        add_message_to_debounce,
        start_debounce_session,
    )

    if is_user_debouncing(board_id, user_id):
        absorbed = await add_message_to_debounce(
            board_id=board_id,
            user_id=user_id,
            post_num=post_num or 0,
            text=str(text),
            reply_to_post=reply_to_post,
            now=time.time(),
            has_media=has_media or None,
            has_media_desc=has_media_desc,
        )
        if absorbed:
            return True

    inferred_parent = extract_inferred_parent_post_num(text_s, self_post_num=post_num)
    effective_parent = reply_to_post or inferred_parent

    parent_post_data, parent_c_obj, is_rl_target, parent_is_ai = await _load_reply_target_meta(effective_parent)
    if is_rl_target:
        logger.debug(f"[CyberchadRateLimit] Target post {effective_parent} is rate_limit_rejection. Suppressing self-roast loop.")
        return False

    now = time.time()
    recent_fight_active, recent_board_lines = _check_recent_fight_active(board_id, now)

    is_candidate, gate_reason, gate_parent = pre_gate_cyberchad_candidate(
        text_s,
        user_id=user_id,
        board_id=board_id,
        reply_to_post=reply_to_post,
        parent_is_ai=parent_is_ai,
        has_media_desc=has_media_desc,
        recent_fight_active=recent_fight_active,
        self_post_num=post_num,
    )
    if not is_candidate:
        return False

    if gate_reason not in ("reply_to_ai", "soft_alias", "reply_call_or_question"):
        if _is_pure_url_or_promo_spam(text_s):
            logger.debug(f"[Cyberchad] Skipping passive candidate on pure URL/promo spam post #{post_num} from user {user_id}.")
            return False
        board_posts_cnt = await _get_user_board_post_count_fast(user_id, board_id, now)
        if board_posts_cnt is not None and board_posts_cnt < 3:
            logger.debug(
                f"[Cyberchad] Newcomer soft landing: skipping passive candidate for user {user_id} "
                f"on /{board_id}/ ({board_posts_cnt} < 3 posts)."
            )
            return False

    effective_parent = gate_parent or effective_parent
    if effective_parent and parent_post_data is None:
        parent_post_data, parent_c_obj, is_rl_target, parent_is_ai = await _load_reply_target_meta(effective_parent)
        if is_rl_target:
            return False

    from common.cyberchad_guard import (
        check_cyberchad_abuse_and_suppress,
        is_hard_safety_bait,
        record_cyberchad_trigger_approved,
        record_prompt_injection_attempt,
        reset_user_board_guard,
        _USER_JAILBREAK_ATTEMPTS,
        _USER_SHADOW_IGNORE_UNTIL,
    )

    async def _evaluate_and_dispatch(
        eval_bot: Bot,
        eval_board: str,
        eval_uid: int,
        eval_text: str,
        eval_post_num: int | None,
        eval_reply_to: int | None,
        eval_stream: str,
        eval_now: float,
        eval_has_media_desc: bool = has_media_desc,
    ) -> bool:
        # Prefer the latest inline >>num when user adds a second target inside a debounced batch
        all_inf_parents = extract_all_inferred_parent_post_nums(eval_text, self_post_num=eval_post_num)
        inf_parent = all_inf_parents[-1] if all_inf_parents else None
        eff_parent = eval_reply_to or inf_parent
        p_data, p_c, p_rl, p_is_ai = await _load_reply_target_meta(eff_parent)
        if p_rl:
            return False

        # P2 #8: If replying to an AI post while explicitly referencing >>human_post in text
        # (e.g. "киберчед разъеби >>500"), inspect the referenced post so parent_is_ai doesn't
        # force target_mode="caller" away from the human target.
        if p_is_ai and inf_parent and inf_parent != eff_parent:
            inf_data, inf_c, inf_rl, inf_is_ai = await _load_reply_target_meta(inf_parent)
            if inf_data is not None and not inf_rl and not inf_is_ai:
                eff_parent = inf_parent
                p_data, p_c, p_rl, p_is_ai = inf_data, inf_c, inf_rl, inf_is_ai

        has_caller_amulet = False
        is_active_user = False
        try:
            from common.db_pool import get_pool
            db_am = await get_pool()
            has_caller_amulet, is_active_user = await _load_user_chad_flags(db_am, eval_uid, eval_board, eval_now)
        except Exception as e:
            logger.debug(f"[Cyberchad] DB pool check error in router: {e}")

        has_target_amulet = False
        target_uid = (p_data.get("author_id") or p_data.get("author")) if isinstance(p_data, dict) else None
        if isinstance(target_uid, int) and target_uid > 0 and target_uid != eval_uid and not p_is_ai:
            try:
                from common.db_pool import get_pool
                db_am2 = await get_pool()
                has_target_amulet, _ = await _load_user_chad_flags(db_am2, target_uid, eval_board, eval_now)
            except Exception:
                has_target_amulet = False

        fight_active, board_lines = _check_recent_fight_active(eval_board, eval_now)
        decision = await evaluate_cyberchad_trigger(
            eval_text,
            board_id=eval_board,
            user_id=eval_uid,
            post_num=eval_post_num,
            reply_to_post=eff_parent,
            parent_text=_extract_parent_text_snippet(p_data, p_c),
            parent_is_ai=p_is_ai,
            has_caller_amulet=has_caller_amulet,
            has_target_amulet=has_target_amulet,
            has_media_desc=eval_has_media_desc,
            recent_fight_active=fight_active,
            recent_board_lines=board_lines,
        )

        if not decision.should_respond:
            # Never commit _CYBERCHAD_USER_LAST_DIRECT or guard approval when decision says NO!
            return False

        is_direct = decision.trigger_kind in ("direct_summon", "reply_to_ai")
        if not is_direct:
            if _is_pure_url_or_promo_spam(eval_text):
                logger.debug(
                    f"[Cyberchad] Skipping passive {decision.trigger_kind} on pure URL/promo spam post #{eval_post_num}."
                )
                return False
            board_posts_cnt = await _get_user_board_post_count_fast(eval_uid, eval_board, eval_now)
            if board_posts_cnt is not None and board_posts_cnt < 3:
                logger.debug(
                    f"[Cyberchad] Newcomer soft landing: skipping passive {decision.trigger_kind} for user {eval_uid} "
                    f"on /{eval_board}/ ({board_posts_cnt} < 3 posts)."
                )
                return False
        if is_direct:
            if (
                (eval_board, eval_uid) not in _CYBERCHAD_USER_LAST_DIRECT
                and _USER_SHADOW_IGNORE_UNTIL.get((eval_board, eval_uid), 0.0) <= eval_now
                and not _USER_JAILBREAK_ATTEMPTS.get((eval_board, eval_uid))
            ):
                reset_user_board_guard(eval_board, eval_uid)

        if decision.is_prompt_injection:
            record_prompt_injection_attempt(eval_board, eval_uid, now=eval_now)

        if is_direct:
            user_cooldown = 10.0 if is_active_user else 30.0
            if has_caller_amulet:
                user_cooldown = 5.0
            dec_conf = float(getattr(decision, "confidence", 0.0) or 0.0)
            direct_max_cooldown = (
                30.0 if (decision.trigger_kind == "direct_summon" and dec_conf >= 0.80) else None
            )

            should_suppress, suppress_reason, allow_voice = check_cyberchad_abuse_and_suppress(
                user_id=eval_uid,
                board_id=eval_board,
                text=eval_text,
                now=eval_now,
                base_cooldown=user_cooldown,
                max_cooldown=direct_max_cooldown,
            )
            effective_cooldown = user_cooldown
            m_cd = re.search(r"(\d+(?:\.\d+)?)s$", suppress_reason or "")
            if m_cd:
                effective_cooldown = float(m_cd.group(1))
            last_direct = _CYBERCHAD_USER_LAST_DIRECT.get((eval_board, eval_uid), 0.0)
            is_under_cooldown = (eval_now - last_direct < user_cooldown)

            if should_suppress or is_under_cooldown:
                if has_caller_amulet and allow_voice:
                    await _maybe_send_amulet_cooldown_voice(eval_bot, eval_board, eval_uid, eval_post_num, eval_stream, eval_now)
                else:
                    if should_suppress and suppress_reason and not suppress_reason.startswith("cooldown_active"):
                        logger.info(
                            f"⏳ [Cyberchad Rate Limit] User {eval_uid} (active={is_active_user}, "
                            f"kind={decision.trigger_kind}, conf={dec_conf:.2f}) suppressed "
                            f"({suppress_reason}). Silent drop."
                        )
                    else:
                        logger.info(
                            f"⏳ [Cyberchad Rate Limit] User {eval_uid} (active={is_active_user}, "
                            f"kind={decision.trigger_kind}, conf={dec_conf:.2f}) rate limited "
                            f"({eval_now - last_direct:.1f}s < {effective_cooldown:.1f}s, "
                            f"reason={suppress_reason or 'router_cooldown'}). Silent drop."
                        )
                return False

        # Commit direct cooldown ONLY after intervention returns non-False
        # (so busy _ACTIVE_CHAD_BOARDS skips/errors never burn the user's 30s cooldown).
        intervene_res = await register_post_and_maybe_trigger_cyberchad_intervention(
            eval_bot,
            eval_board,
            eval_uid,
            eval_text,
            post_num=eval_post_num,
            reply_to_post=eval_reply_to,
            stream=eval_stream,
            is_rate_checked=is_direct,
            decision=decision,
            inferred_parent_post=inf_parent,
        )
        if intervene_res is False:
            return False
        if is_direct:
            _CYBERCHAD_USER_LAST_DIRECT[(eval_board, eval_uid)] = eval_now
            record_cyberchad_trigger_approved(eval_board, eval_uid, eval_text, now=eval_now)
        return True

    # Non-mutating pre-debounce check: only block active shadow ignore or hard safety bait
    # (CSAM / suicide / quota-abuse). Normal/active/amulet rate-limiting runs inside
    # _evaluate_and_dispatch ONLY after decision.should_respond == True.
    if _USER_SHADOW_IGNORE_UNTIL.get((board_id, user_id), 0.0) > now:
        return False
    is_hard, _ = is_hard_safety_bait(text_s)
    if is_hard:
        check_cyberchad_abuse_and_suppress(
            user_id=user_id, board_id=board_id, text=text_s, now=now, base_cooldown=30.0
        )
        return False

    if debounce is None:
        in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        debounce = not in_test_env

    # Start debounce for explicit/direct-looking candidates so multi-message batches
    # get evaluated ONCE on flush with the full combined_text.
    if debounce and gate_reason in ("reply_to_ai", "soft_alias", "reply_call_or_question"):
        async def _on_debounce_flush(session, combined_text, target_pnum, parent_pnum):
            await _evaluate_and_dispatch(
                session.bot, session.board_id, session.user_id, combined_text,
                target_pnum, parent_pnum, session.stream, time.time(),
                eval_has_media_desc=bool(getattr(session, "has_media_desc", has_media_desc)),
            )

        start_debounce_session(
            bot=bot,
            board_id=board_id,
            user_id=user_id,
            post_num=post_num or 0,
            text=text_s,
            reply_to_post=reply_to_post,
            stream=stream,
            on_flush=_on_debounce_flush,
            max_wait_seconds=debounce_seconds,
            silence_seconds=silence_seconds,
            now=now,
            has_media=has_media or None,
            has_media_desc=has_media_desc,
        )
        return True

    return await _evaluate_and_dispatch(bot, board_id, user_id, text_s, post_num, reply_to_post, stream, now)


handle_cyberchad_rate_limit_and_trigger = trigger_cyberchad_with_rate_limit


@message_router.callback_query(F.data.startswith("snitch:"))
async def on_snitch_callback_query(callback: types.CallbackQuery):
    """
    Автостукач (Auto-Snitch): обработка действий админа в 1 клик
    (бан/сжечь, подтвердить мут 24ч, запретить медиа, размутить/оправдать).
    """
    try:
        from admin_manager import handle_snitch_callback
        await handle_snitch_callback(callback)
    except Exception as e:
        logger.error(f"[on_snitch_callback_query] Unhandled error: {e}", exc_info=True)
        try:
            from common.bot_helpers import safe_callback_answer
            await safe_callback_answer(callback, "⚠️ Ошибка обработки действия Автостукача", show_alert=True)
        except Exception:
            pass

# Duel logic


# ──────────────────────────────────────────
# Anime state & External media resilience
# ──────────────────────────────────────────
ANIME_DOWNLOAD_MAX_WAIT_SEC: float = 12.0


async def notify_service_timeout(
    bot: Bot,
    chat_id: int,
    service_name: str = "Медиа-сервис",
    custom_text: str | None = None
) -> None:
    """
    Sends a fast, clear notification to the user when an external service stalls or times out.
    Auto-deletes after 10 seconds to keep chats clean.
    """
    text = custom_text or f"⚠️ {service_name} временно не отвечает. Запрос отменен, попробуйте повторить позже."
    try:
        sent = await bot.send_message(chat_id=chat_id, text=text)
        from common.bot_helpers import delete_message_after_delay
        from common.task_manager import spawn_task
        spawn_task(delete_message_after_delay(sent, 10))
    except Exception as exc:
        logger.debug(f"Failed to send service timeout notification to {chat_id}: {exc}")



# Reactions & Mimicry Anti-Exploit
_daily_mimic_author_rewards: dict[int, list[float]] = {}
_daily_mimic_author_penalties: dict[int, list[float]] = {}
_daily_mimic_reward_lock = asyncio.Lock()
MAX_MIMIC_PAID_REACTIONS_PER_DAY = 2
MAX_MIMIC_PENALTY_PER_DAY = 1
MAX_MIMIC_SHEKELS_PER_DAY = 750
MAX_REACTION_PAIR_PAID_PER_DAY = 3


def _extract_caption_html(msg: Any) -> str:
    """Safely extracts caption HTML on aiogram 3.x without pulling unrelated text."""
    cap_plain = getattr(msg, 'caption', None)
    if isinstance(cap_plain, str) and cap_plain:
        html_val = getattr(msg, 'html_text', None)
        if isinstance(html_val, str) and html_val:
            return html_val
        return cap_plain
    return ""


def _resolve_interactive_bot(effective_board_id: str | None = None) -> Optional[Bot]:
    """Resolves a live interactive bot via GLOBAL_BOTS or global_bot_pool.get_main_bot()."""
    try:
        from shared_state import GLOBAL_BOTS
        if effective_board_id and isinstance(GLOBAL_BOTS, dict):
            board_bot = GLOBAL_BOTS.get(effective_board_id)
            if board_bot is not None:
                return board_bot
    except Exception:
        pass
    try:
        from common.bot_pool import global_bot_pool
        if global_bot_pool is not None and hasattr(global_bot_pool, 'get_main_bot'):
            main_bot = global_bot_pool.get_main_bot()
            if main_bot is not None:
                return main_bot
    except Exception:
        pass
    try:
        from shared_state import GLOBAL_BOTS
        if isinstance(GLOBAL_BOTS, dict):
            return GLOBAL_BOTS.get('b') or next((b for b in GLOBAL_BOTS.values() if b is not None), None)
    except Exception:
        pass
    return None


def _prune_daily_mimic_author_rewards(now_ts: float, max_entries: int = 2000) -> None:
    """Removes authors whose mimic reward timestamps are older than 24h and bounds dict size."""
    expired_uids = [
        uid for uid, ts_list in list(_daily_mimic_author_rewards.items())
        if not ts_list or all((now_ts - t) >= 86400.0 for t in ts_list)
    ]
    for uid in expired_uids:
        _daily_mimic_author_rewards.pop(uid, None)
    if len(_daily_mimic_author_rewards) > max_entries:
        excess = len(_daily_mimic_author_rewards) - max_entries
        oldest_uids = sorted(
            _daily_mimic_author_rewards.items(),
            key=lambda kv: max(kv[1]) if kv[1] else 0.0,
        )[:excess]
        for uid, _ in oldest_uids:
            _daily_mimic_author_rewards.pop(uid, None)


def _pick_active_media_group_key(base_key: str) -> str:
    """Returns base_key unless already processing/sent; otherwise picks an overflow ':late:<n>' key."""
    key = base_key
    suffix = 1
    while (
        key in sent_media_groups
        or (current_media_groups.get(key) is not None and current_media_groups[key].get('status') == 'processing')
    ):
        key = f"{base_key}:late:{suffix}"
        suffix += 1
    return key


_REACTION_DM_PAIR_COOLDOWN: dict[tuple[int, int, int], float] = {}
_REACTION_DM_PAIR_COOLDOWN_SEC: float = 300.0
_REACTION_DM_EMOJI_COOLDOWN: dict[tuple[int, int, str], float] = {}
_REACTION_DM_EMOJI_COOLDOWN_SEC: float = 120.0
_REACTION_DM_AUTHOR_LAST_TS: dict[int, float] = {}
_REACTION_DM_AUTHOR_MIN_GAP_SEC: float = 15.0
_REACTION_DM_CACHE_MAX_ENTRIES: int = 5000


def _prune_reaction_dm_caches(now_n: float) -> None:
    """Prunes expired keys and enforces upper bounds on reaction DM dedup dicts."""
    for cache, ttl in (
        (_REACTION_DM_PAIR_COOLDOWN, _REACTION_DM_PAIR_COOLDOWN_SEC),
        (_REACTION_DM_EMOJI_COOLDOWN, _REACTION_DM_EMOJI_COOLDOWN_SEC),
        (_REACTION_DM_AUTHOR_LAST_TS, _REACTION_DM_AUTHOR_MIN_GAP_SEC),
    ):
        if len(cache) <= _REACTION_DM_CACHE_MAX_ENTRIES:
            continue
        cutoff = now_n - ttl
        for k, ts in list(cache.items()):
            if ts < cutoff:
                cache.pop(k, None)
        if len(cache) > _REACTION_DM_CACHE_MAX_ENTRIES:
            excess = len(cache) - _REACTION_DM_CACHE_MAX_ENTRIES
            oldest = sorted(cache.items(), key=lambda kv: kv[1])[:excess]
            for k, _ in oldest:
                cache.pop(k, None)


async def send_author_reaction_notification(
    author_id: int,
    notify_text: str,
    reply_to_message_id: Optional[int] = None,
    bot_instance: Optional[Bot] = None,
    disable_notification: bool = True,
) -> bool:
    """
    Sends a reaction notification to the post author.
    1. Tries sending with reply_to_message_id if provided.
    2. If TelegramBadRequest occurs (e.g. message not found in user's DM chat), immediately falls back to plain message.
    3. If the primary bot cannot message the user (bot blocked or user hasn't started this bot), iterates interactive fallback bots (skipping upload-only workers).
    """
    if not author_id or not notify_text:
        return False

    bots_to_try: list[Bot] = []
    if bot_instance:
        bots_to_try.append(bot_instance)

    try:
        from common.bot_pool import global_bot_pool
        if global_bot_pool:
            is_upload_fn = getattr(global_bot_pool, "is_upload_only_bot", None)
            main_bot = global_bot_pool.get_main_bot()
            if main_bot and main_bot not in bots_to_try:
                if not (callable(is_upload_fn) and is_upload_fn(main_bot) is True):
                    bots_to_try.append(main_bot)
            for b in getattr(global_bot_pool, "all_bots", []):
                if b and b not in bots_to_try:
                    if callable(is_upload_fn) and is_upload_fn(b) is True:
                        continue
                    bots_to_try.append(b)
    except Exception as e:
        logger.debug(f"[send_author_reaction_notification] could not resolve bot pool: {e}")

    try:
        import __main__ as main_mod
        from common.bot_pool import global_bot_pool as _gbp
        _is_upload_fn = getattr(_gbp, "is_upload_only_bot", None) if _gbp else None
        for b in getattr(main_mod, "GLOBAL_BOTS", {}).values():
            if b and b not in bots_to_try:
                if callable(_is_upload_fn) and _is_upload_fn(b) is True:
                    continue
                bots_to_try.append(b)
    except Exception as e:
        logger.debug(f"[send_author_reaction_notification] could not resolve GLOBAL_BOTS: {e}")

    for current_bot in bots_to_try:
        # Step 1: try sending with reply_to_message_id
        if reply_to_message_id:
            try:
                await current_bot.send_message(
                    author_id,
                    notify_text,
                    reply_to_message_id=reply_to_message_id,
                    parse_mode="HTML",
                    disable_notification=disable_notification,
                )
                logger.info(f"✅ [REACTION_NOTIFY] Sent reply DM to author {author_id} (reply_to={reply_to_message_id})")
                return True
            except TelegramRetryAfter as flood:
                if flood.retry_after <= 15:
                    await asyncio.sleep(flood.retry_after + 0.5)
                    try:
                        await current_bot.send_message(
                            author_id,
                            notify_text,
                            reply_to_message_id=reply_to_message_id,
                            parse_mode="HTML",
                            disable_notification=disable_notification,
                        )
                        logger.info(f"✅ [REACTION_NOTIFY] Sent reply DM after RetryAfter to author {author_id}")
                        return True
                    except Exception:
                        pass
            except TelegramBadRequest as bad_req:
                logger.debug(f"[send_author_reaction_notification] reply_to failed ({bad_req}), falling back to plain send")
            except TelegramForbiddenError:
                continue
            except Exception as e:
                logger.debug(f"[send_author_reaction_notification] unexpected reply error: {e}")

        # Step 2: send plain notification without reply_to_message_id
        try:
            await current_bot.send_message(
                author_id,
                notify_text,
                parse_mode="HTML",
                disable_notification=disable_notification,
            )
            logger.info(f"✅ [REACTION_NOTIFY] Sent plain DM to author {author_id}")
            return True
        except TelegramRetryAfter as flood:
            if flood.retry_after <= 15:
                await asyncio.sleep(flood.retry_after + 0.5)
                try:
                    await current_bot.send_message(
                        author_id,
                        notify_text,
                        parse_mode="HTML",
                        disable_notification=disable_notification,
                    )
                    logger.info(f"✅ [REACTION_NOTIFY] Sent plain DM after RetryAfter to author {author_id}")
                    return True
                except Exception:
                    pass
        except TelegramForbiddenError:
            continue
        except TelegramBadRequest as e:
            logger.debug(f"[send_author_reaction_notification] plain send failed ({e}), trying next bot")
            continue
        except Exception as e:
            logger.warning(f"[send_author_reaction_notification] unexpected error ({e}), trying next bot")
            continue

    logger.warning(f"⚠️ [REACTION_NOTIFY] Failed to send DM notification to author {author_id} across {len(bots_to_try)} bot(s)")
    return False


@message_router.message_reaction()
async def handle_message_reaction(
    reaction: types.MessageReactionUpdated,
    board_id: str | None,
    bot_instance: Optional[Bot] = None,
    bot: Optional[Bot] = None,
    **kwargs
):
    """
    Обрабатывает реакции: уведомления автору и репост в канал "Лучшее".
    Исправлено: теперь ищет пост в БД, если он выгружен из RAM.
    """
    try:
        # reaction.user — необязательное поле Telegram API: оно приходит только
        # для неанонимного пользователя, иначе заполняется actor_chat (реакция
        # от имени канала или анонимного админа). Раньше на таком апдейте
        # user.id давал AttributeError, его проглатывал внешний except, и в лог
        # уходила невнятная «Ошибка в handle_message_reaction».
        if reaction.user is None:
            return
        user_id = reaction.user.id
        now = time.time()
        if not is_admin(user_id, board_id):
            if now - reaction_ratelimit[user_id] < 0.5:
                return
            reaction_ratelimit[user_id] = now
        else:
            reaction_ratelimit[user_id] = now
        chat_id = reaction.chat.id
        message_id = reaction.message_id
        if not board_id: return
        b_data = board_data.get(board_id)
        if not b_data:
            return

        if not is_admin(user_id, board_id):
            from common.database import is_shadow_muted as check_db_shadow_muted
            is_shadow_muted = ((user_id in b_data.get('shadow_mutes', {}) and
                                b_data['shadow_mutes'][user_id] > datetime.now(UTC)) or
                               await check_db_shadow_muted(user_id, board_id))
            if is_shadow_muted or user_id in b_data.get('reaction_banned_users', set()):
                return
        post_num = None
        async with storage_lock:
            post_num = message_to_post.get((chat_id, message_id))
        if not post_num:
            db_info = await get_post_info_by_copy(chat_id, message_id)
            if db_info:
                post_num, _ = db_info
                db_post = await get_post_by_num(post_num)
                if db_post:
                    content_dict = db_post['content'] if isinstance(db_post['content'], dict) else {}
                    reactions_dict = content_dict.get('reactions', {'users': {}})
                    raw_ts = db_post.get('timestamp')
                    try:
                        ts_clamped = max(0.0, min(4102444800.0, float(raw_ts))) if isinstance(raw_ts, (int, float)) else None
                    except (TypeError, ValueError):
                        ts_clamped = None
                    async with storage_lock:
                        messages_storage[post_num] = {
                            'author_id': db_post['author_id'],
                            'timestamp': datetime.fromtimestamp(ts_clamped, UTC) if ts_clamped is not None else raw_ts,
                            'content': content_dict,
                            'reactions': reactions_dict,
                            'forwarded_to_best': bool(content_dict.get('forwarded_to_best')),
                            'board_id': db_post['board_id'],
                            'thread_id': db_post.get('thread_id')
                        }
                        message_to_post[(chat_id, message_id)] = post_num
                        _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)

        if not post_num:
            return

        author_message_id_for_reply = None
        current_positive_count = 0
        is_already_best = False

        async with storage_lock:
            post_data = messages_storage.get(post_num)
            if not post_data:
                return

            author_id = post_data.get('author_id')
            if author_id:
                raw_reply = post_to_messages.get(post_num, {}).get(author_id)
                author_message_id_for_reply = raw_reply[0] if isinstance(raw_reply, list) else raw_reply

        if not author_message_id_for_reply and author_id:
            try:
                db_conn = await get_pool()
                async with db_conn.execute("SELECT message_id FROM PostCopies WHERE post_num = ? AND recipient_id = ? ORDER BY message_id ASC LIMIT 1", (post_num, author_id)) as c:
                    r = await c.fetchone()
                    if r:
                        author_message_id_for_reply = r[0]
            except Exception:
                pass

        content_to_save = {}
        async with storage_lock:
            if 'reactions' not in post_data or not isinstance(post_data.get('reactions'), dict) or 'users' not in post_data['reactions']:
                if isinstance(post_data.get('content'), dict) and 'reactions' in post_data['content']:
                    post_data['reactions'] = post_data['content']['reactions']
                else:
                    post_data['reactions'] = {'users': {}}
            if 'users' not in post_data['reactions'] or not isinstance(post_data['reactions']['users'], dict):
                post_data['reactions']['users'] = {}

            reactions_storage = post_data['reactions']['users']
            old_emojis = set(reactions_storage.get(user_id, []) or reactions_storage.get(str(user_id), []))
            new_emojis = [r.emoji for r in reaction.new_reaction if r.type == 'emoji']

            if not new_emojis:
                reactions_storage.pop(user_id, None)
                reactions_storage.pop(str(user_id), None)
            else:
                reactions_storage[user_id] = new_emojis[:2]
                reactions_storage.pop(str(user_id), None)

            # Синхронизируем реакции в content для сохранения в БД
            if isinstance(post_data.get('content'), dict):
                post_data['content']['reactions'] = post_data['reactions']

            for u_emojis in reactions_storage.values():
                for em in u_emojis:
                    if em in POSITIVE_REACTIONS or em in LAUGHING_REACTIONS:
                        current_positive_count += 1

            is_already_best = post_data.get('forwarded_to_best', False)
            raw_content = post_data.get('content')
            content_to_save = raw_content.copy() if isinstance(raw_content, dict) else {}

        # Сохраняем обновленный контент с реакциями в БД (вне lock для производительности)
        if content_to_save:
            await update_post_content(post_num, content_to_save)

        # Публикация в канал «Лучшее» при достижении порога лайков (4+ для /b/, 3+ для малых досок)
        from shared_state import LIKES_THRESHOLD
        best_threshold = 3 if board_id and board_id not in ('b',) else LIKES_THRESHOLD
        if current_positive_count >= best_threshold and not is_already_best:
            final_bot = bot_instance or bot or getattr(reaction, 'bot', None)
            if final_bot:
                try:
                    from news_channel_publisher import publish_to_best_channel
                    spawn_task(publish_to_best_channel(final_bot, board_id, post_num, post_data, current_positive_count))
                except Exception as e:
                    logger.warning(f"Error triggering publish_to_best_channel for #{post_num}: {e}")
        if author_id == user_id or author_id == 0: return
        REACTION_LIMIT_PER_MINUTE = 5
        REACTION_WINDOW_SECONDS = 60
        should_trigger_edit = True
        if not is_admin(user_id, board_id):
            rate_tracker = b_data['reaction_rate_tracker'][user_id]
            now = time.time()
            while rate_tracker and now - rate_tracker[0] > REACTION_WINDOW_SECONDS:
                if isinstance(rate_tracker, list):
                    rate_tracker.pop(0)
                else:
                    rate_tracker.popleft()
            if len(rate_tracker) >= REACTION_LIMIT_PER_MINUTE:
                should_trigger_edit = False
                if post_num not in b_data['reaction_queue'][user_id]:
                    b_data['reaction_queue'][user_id].append(post_num)
            else:
                rate_tracker.append(now)
        # === ENTERPRISE ЛОГИКА НАЧИСЛЕНИЯ/СПИСАНИЯ ШЕКЕЛЕЙ (SQLITE ATOMIC + ANTI-ABUSE) ===
        if author_id and author_id != user_id and author_id != 0:
            action = None
            async with storage_lock:
                post_data = messages_storage.get(post_num)
                if post_data:
                    # Инициализируем хранилище оплаченных реакторов для этого поста: {user_id: 'like' | 'dislike' | 'neutral'}
                    if 'paid_reactors' not in post_data or not isinstance(post_data['paid_reactors'], dict):
                        old_paid = post_data.get('paid_reactors', set())
                        post_data['paid_reactors'] = {uid: 'like' for uid in old_paid} if isinstance(old_paid, set) else {}

                    paid_reactors = post_data['paid_reactors']

                    # Определяем тип новой реакции
                    is_new_positive = any(em in POSITIVE_REACTIONS or em in LAUGHING_REACTIONS for em in new_emojis)
                    is_new_negative = any(em in NEGATIVE_REACTIONS or em in INSULT_REACTIONS or em in CLOWN_REACTION for em in new_emojis)
                    is_new_neutral = bool(new_emojis) and not is_new_positive and not is_new_negative

                    new_type = None
                    if is_new_positive:
                        new_type = 'like'
                    elif is_new_negative:
                        new_type = 'dislike'
                    elif is_new_neutral:
                        new_type = 'neutral'

                    # Защита от фарма add->remove->add и переключения like<->neutral<->dislike:
                    # каждый реактор может быть учтён экономически не более 1 раза на пост.
                    if new_type is not None and user_id not in paid_reactors:
                        paid_reactors[user_id] = new_type
                        action = new_type

            if action is not None:
                # Anti-Exploit Guard: check if reaction originates from Virtual Anon Mimic (770100001..770199999)
                is_virtual_mimic = (770100001 <= user_id <= 770199999)
                if is_virtual_mimic:
                    now_ts = time.time()
                    async with _daily_mimic_reward_lock:
                        past_rewards = _daily_mimic_author_rewards.get(author_id, [])
                        _daily_mimic_author_rewards[author_id] = [t for t in past_rewards if (now_ts - t) < 86400.0]
                        if action == 'like':
                            if len(_daily_mimic_author_rewards[author_id]) >= MAX_MIMIC_PAID_REACTIONS_PER_DAY:
                                action = None  # Cap reached: visual reaction is saved, but shekels emission is suppressed
                            else:
                                _daily_mimic_author_rewards[author_id].append(now_ts)

                if action is not None:
                    reactor_tag = get_anon_id(user_id)
                    dedup_marker = f"пост #{post_num} [{reactor_tag}]"
                    pending_dm_notif: Optional[Tuple[Any, int, str]] = None
                    db = await get_pool()

                    async with db_transaction(db):
                        already_paid_in_db = False
                        try:
                            async with db.execute(
                                """
                                SELECT description FROM UserTransactions
                                WHERE user_id = ?
                                  AND category IN ('reaction_bonus', 'reaction_penalty', 'reaction_mimicry_bonus', 'reaction_mimicry_penalty')
                                  AND description LIKE ?
                                LIMIT 1
                                """,
                                (author_id, f"%{dedup_marker}%"),
                            ) as c_dup:
                                dup_row = await c_dup.fetchone()
                                if dup_row and isinstance(dup_row[0], str) and dedup_marker in dup_row[0]:
                                    already_paid_in_db = True
                        except Exception as dup_err:
                            already_paid_in_db = True
                            logger.warning(
                                "Reaction dedup DB check failed (fail-closed) for author=%s post=%s reactor=%s: %s",
                                author_id, post_num, user_id, dup_err,
                            )

                        if not already_paid_in_db and action in ('like', 'neutral'):
                            pair_since_ts = int(time.time()) - 86400
                            pair_tag_pattern = f"% [{reactor_tag}]"
                            try:
                                async with db.execute(
                                    """
                                    SELECT COUNT(*) FROM UserTransactions
                                    WHERE user_id = ?
                                      AND category = 'reaction_bonus'
                                      AND timestamp >= ?
                                      AND description LIKE ?
                                    """,
                                    (author_id, pair_since_ts, pair_tag_pattern),
                                ) as c_pair:
                                    pair_row = await c_pair.fetchone()
                                    if pair_row and isinstance(pair_row[0], (int, float)) and pair_row[0] >= MAX_REACTION_PAIR_PAID_PER_DAY:
                                        already_paid_in_db = True
                            except Exception as pair_err:
                                already_paid_in_db = True
                                logger.warning(
                                    "Reaction pair cap DB check failed (fail-closed) for author=%s reactor=%s: %s",
                                    author_id, user_id, pair_err,
                                )

                        if not already_paid_in_db:
                            if action == 'like':
                                # Награда за качественный пост (сопоставимо со сменами работы 150-450 ₪):
                                # 75% случаев: 150-300 ₪
                                # 20% случаев: 320-500 ₪ (годный контент / жирный лайк)
                                # 5% случаев: 550-850 ₪ (святая база / джекпот)
                                roll_like = random.random()
                                if roll_like < 0.75:
                                    reward_amount = random.randint(150, 300)
                                elif roll_like < 0.95:
                                    reward_amount = random.randint(320, 500)
                                else:
                                    reward_amount = random.randint(550, 850)

                                await db.execute(
                                    """
                                    INSERT INTO Users (user_id, board_id, balance, reaction_reward_counter) 
                                    VALUES (?, ?, ?, 1) 
                                    ON CONFLICT(user_id, board_id) DO UPDATE SET 
                                    balance = balance + ?, 
                                    reaction_reward_counter = COALESCE(reaction_reward_counter, 0) + 1
                                    """,
                                    (author_id, board_id, reward_amount, reward_amount)
                                )
                                await record_user_transaction(
                                    db,
                                    author_id,
                                    reward_amount,
                                    "reaction_bonus",
                                    f"Бонус за лайк на {dedup_marker}",
                                )
                                batch_key = (author_id, board_id)
                                if len(_REACTION_REWARD_BATCH_SUMS) > 10000 and batch_key not in _REACTION_REWARD_BATCH_SUMS:
                                    _REACTION_REWARD_BATCH_SUMS.pop(next(iter(_REACTION_REWARD_BATCH_SUMS)), None)
                                _REACTION_REWARD_BATCH_SUMS[batch_key] = _REACTION_REWARD_BATCH_SUMS.get(batch_key, 0) + reward_amount

                                # Проверяем счетчик наград для отправки уведомления (каждые 5 лайков)
                                async with db.execute(
                                    "SELECT reaction_reward_counter FROM Users WHERE user_id = ? AND board_id = ?",
                                    (author_id, board_id)
                                ) as c:
                                    row = await c.fetchone()

                                if row and isinstance(row[0], (int, float)) and row[0] >= 5:
                                    batch_cnt = int(row[0])
                                    await db.execute(
                                        "UPDATE Users SET reaction_reward_counter = 0 WHERE user_id = ? AND board_id = ?",
                                        (author_id, board_id)
                                    )
                                    display_reward = _REACTION_REWARD_BATCH_SUMS.pop(batch_key, 0)
                                    try:
                                        async with db.execute(
                                            """
                                            SELECT COALESCE(SUM(amount), 0) FROM (
                                                SELECT amount FROM UserTransactions
                                                WHERE user_id = ? AND category = 'reaction_bonus'
                                                  AND amount > 0 AND description LIKE 'Бонус за лайк%'
                                                ORDER BY id DESC LIMIT ?
                                            )
                                            """,
                                            (author_id, batch_cnt),
                                        ) as c_rsum:
                                            rsum_row = await c_rsum.fetchone()
                                            if rsum_row and isinstance(rsum_row[0], (int, float)) and rsum_row[0] > 0:
                                                display_reward = int(round(rsum_row[0]))
                                    except Exception:
                                        pass

                                    async with db.execute("SELECT SUM(balance) FROM Users WHERE user_id = ?", (author_id,)) as c_sum:
                                        sum_row = await c_sum.fetchone()
                                        global_balance = sum_row[0] if sum_row and sum_row[0] else 0

                                    if display_reward > 0 and random.random() < 0.5:
                                        notif_tpl = random.choice(EARNING_NOTIFICATIONS)
                                        notif_text = notif_tpl.format(amount=int(display_reward), balance=int(global_balance)).replace("RUB", "₪").replace("₽", "₪")
                                        final_bot = bot_instance if bot_instance else reaction.bot
                                        pending_dm_notif = (final_bot, author_id, notif_text)

                            elif action == 'dislike':
                                # Штраф за дизлайк/сажу (мотивирует не шитпостить):
                                # 80% случаев: 75-175 ₪
                                # 20% случаев: 200-320 ₪ (закидали тухлыми помидорами)
                                if random.random() < 0.80:
                                    penalty_amount = random.randint(75, 175)
                                else:
                                    penalty_amount = random.randint(200, 320)

                                if is_virtual_mimic:
                                    # Soft overdraft protection: do not deduct penalty if user has zero or negative balance
                                    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = ?", (author_id, board_id)) as cur_bal:
                                        bal_row = await cur_bal.fetchone()
                                        current_bal = bal_row[0] if bal_row and bal_row[0] else 0
                                    if current_bal <= 0:
                                        penalty_amount = 0
                                    else:
                                        penalty_amount = min(penalty_amount, current_bal)

                                deducted = False
                                if penalty_amount > 0:
                                    deduct_res = await deduct_user_global_balance(db, author_id, board_id, penalty_amount)
                                    if isinstance(deduct_res, (tuple, list)) and len(deduct_res) > 0:
                                        deducted = bool(deduct_res[0])
                                    elif isinstance(deduct_res, (bool, int, float)):
                                        deducted = bool(deduct_res)

                                if deducted:
                                    await record_user_transaction(
                                        db,
                                        author_id,
                                        -penalty_amount,
                                        "reaction_penalty",
                                        f"Штраф за дизлайк на {dedup_marker}",
                                    )
                                    await db.execute(
                                        """
                                        INSERT INTO Users (user_id, board_id, balance, reaction_penalty_counter) 
                                        VALUES (?, ?, 0, 1) 
                                        ON CONFLICT(user_id, board_id) DO UPDATE SET 
                                        reaction_penalty_counter = COALESCE(reaction_penalty_counter, 0) + 1
                                        """,
                                        (author_id, board_id)
                                    )
                                    p_batch_key = (author_id, board_id)
                                    if len(_REACTION_PENALTY_BATCH_SUMS) > 10000 and p_batch_key not in _REACTION_PENALTY_BATCH_SUMS:
                                        _REACTION_PENALTY_BATCH_SUMS.pop(next(iter(_REACTION_PENALTY_BATCH_SUMS)), None)
                                    _REACTION_PENALTY_BATCH_SUMS[p_batch_key] = _REACTION_PENALTY_BATCH_SUMS.get(p_batch_key, 0) + int(round(penalty_amount))

                                    # Проверяем счетчик штрафов для отправки уведомления (каждые 5 дизлайков)
                                    async with db.execute(
                                        "SELECT reaction_penalty_counter FROM Users WHERE user_id = ? AND board_id = ?",
                                        (author_id, board_id)
                                    ) as c:
                                        row = await c.fetchone()

                                    if row and isinstance(row[0], (int, float)) and row[0] >= 5:
                                        p_batch_cnt = int(row[0])
                                        await db.execute(
                                            "UPDATE Users SET reaction_penalty_counter = 0 WHERE user_id = ? AND board_id = ?",
                                            (author_id, board_id)
                                        )
                                        penalty_display = _REACTION_PENALTY_BATCH_SUMS.pop(p_batch_key, 0)
                                        try:
                                            async with db.execute(
                                                """
                                                SELECT COALESCE(SUM(ABS(amount)), 0) FROM (
                                                    SELECT amount FROM UserTransactions
                                                    WHERE user_id = ? AND category = 'reaction_penalty'
                                                      AND amount < 0
                                                    ORDER BY id DESC LIMIT ?
                                                )
                                                """,
                                                (author_id, p_batch_cnt),
                                            ) as c_psum:
                                                psum_row = await c_psum.fetchone()
                                                if psum_row and isinstance(psum_row[0], (int, float)) and psum_row[0] > 0:
                                                    penalty_display = int(round(psum_row[0]))
                                        except Exception:
                                            pass

                                        async with db.execute("SELECT SUM(balance) FROM Users WHERE user_id = ?", (author_id,)) as c_sum:
                                            sum_row = await c_sum.fetchone()
                                            global_balance = sum_row[0] if sum_row and sum_row[0] else 0

                                        if penalty_display > 0 and random.random() < 0.5:
                                            notif_pool = getattr(shared_state, 'PENALTY_NOTIFICATIONS', None)
                                            if not notif_pool:
                                                try:
                                                    from text_assets import PENALTY_NOTIFICATIONS as P_NOTIFS
                                                    notif_pool = P_NOTIFS
                                                except ImportError:
                                                    notif_pool = [
                                                        "💩 <b>САЖА-ШТРАФ | TGACH</b>\nАноны закидали твой пост сажей! Списано <b>-{amount} ₪</b>.\n💰 Баланс: <code>{balance} ₪</code>\n👉 Пополнить баланс: /work"
                                                    ]
                                            notif_tpl = random.choice(notif_pool)
                                            notif_text = notif_tpl.format(amount=int(penalty_display), balance=int(global_balance)).replace("RUB", "₪").replace("₽", "₪")
                                            notif_text += "\n💡 <i>Оспорь наезд в суде: /court · Оберег от травли: /amulet</i>"
                                            final_bot = bot_instance if bot_instance else reaction.bot
                                            pending_dm_notif = (final_bot, author_id, notif_text)

                            elif action == 'neutral':
                                # Символический бонус за активность/эмодзи в треде (25-65 ₪)
                                neutral_reward = random.randint(25, 65)
                                await db.execute(
                                    """
                                    INSERT INTO Users (user_id, board_id, balance) 
                                    VALUES (?, ?, ?) 
                                    ON CONFLICT(user_id, board_id) DO UPDATE SET 
                                    balance = balance + ?
                                    """,
                                    (author_id, board_id, neutral_reward, neutral_reward)
                                )
                                await record_user_transaction(
                                    db,
                                    author_id,
                                    neutral_reward,
                                    "reaction_bonus",
                                    f"Бонус за реакцию на {dedup_marker}",
                                )

                    if pending_dm_notif:
                        p_bot, p_uid, p_text = pending_dm_notif
                        spawn_task(_send_notification_quietly(p_bot, p_uid, p_text))
        # 1. Уведомление автору в ЛС (не зависит от лимита на редактирование ленты should_trigger_edit)
        author_id_for_notify = None
        text_for_notify = None
        notify_emoji = ""
        newly_added = set(new_emojis) - old_emojis
        if newly_added and author_id and author_id != user_id and author_id != 0:
            async with author_reaction_notify_lock:
                now_n = time.time()
                a_timestamps = author_reaction_notify_tracker[author_id]
                while a_timestamps and a_timestamps[0] <= now_n - 60:
                    if isinstance(a_timestamps, list):
                        a_timestamps.pop(0)
                    else:
                        a_timestamps.popleft()
                pair_key = (author_id, post_num, user_id)
                last_pair_ts = _REACTION_DM_PAIR_COOLDOWN.get(pair_key, 0.0)
                last_author_dm_ts = _REACTION_DM_AUTHOR_LAST_TS.get(author_id, 0.0)
                candidate_emoji = next(
                    (
                        em for em in new_emojis
                        if em in newly_added
                        and (now_n - _REACTION_DM_EMOJI_COOLDOWN.get((author_id, post_num, em), 0.0)) >= _REACTION_DM_EMOJI_COOLDOWN_SEC
                    ),
                    "",
                )
                if (
                    candidate_emoji
                    and now_n - last_pair_ts >= _REACTION_DM_PAIR_COOLDOWN_SEC
                    and now_n - last_author_dm_ts >= _REACTION_DM_AUTHOR_MIN_GAP_SEC
                    and len(a_timestamps) < AUTHOR_NOTIFY_LIMIT_PER_MINUTE
                ):
                    lang = 'en' if board_id == 'int' else 'ru'
                    category = 'neutral'
                    if candidate_emoji in POSITIVE_REACTIONS: category = 'positive'
                    elif candidate_emoji in LAUGHING_REACTIONS: category = 'laughing'
                    elif candidate_emoji in NEGATIVE_REACTIONS: category = 'negative'
                    elif candidate_emoji in CLOWN_REACTION: category = 'clown'
                    elif candidate_emoji in THINKING_REACTIONS: category = 'thinking'
                    elif candidate_emoji in SHOCK_REACTIONS: category = 'shock'
                    elif candidate_emoji in SAD_REACTIONS: category = 'sad'
                    elif candidate_emoji in POLITICAL_REACTIONS: category = 'political'
                    elif candidate_emoji in SYMBOLIC_REACTIONS: category = 'symbolic'
                    elif candidate_emoji in INSULT_REACTIONS: category = 'insult'
                    phrases = REACTION_NOTIFY_PHRASES.get(lang, {}).get(category) or REACTION_NOTIFY_PHRASES.get('ru', {}).get('positive', [])
                    if phrases:
                        phrase_template = random.choice(phrases)
                        try:
                            text_for_notify = phrase_template.format(post_num=post_num)
                        except Exception:
                            text_for_notify = None
                    if text_for_notify:
                        notify_emoji = candidate_emoji
                        author_id_for_notify = author_id
                        _REACTION_DM_PAIR_COOLDOWN[pair_key] = now_n
                        _REACTION_DM_EMOJI_COOLDOWN[(author_id, post_num, candidate_emoji)] = now_n
                        _REACTION_DM_AUTHOR_LAST_TS[author_id] = now_n
                        _prune_reaction_dm_caches(now_n)
                        a_timestamps.append(now_n)

        final_bot_instance = bot_instance or bot or getattr(reaction, 'bot', None)
        if newly_added and author_id and author_id != user_id and author_id != 0 and final_bot_instance:
            spawn_task(_maybe_send_hostile_court_nudge(
                final_bot_instance,
                post_num,
                author_id,
                user_id,
                newly_added,
                board_id,
            ))
        if author_id_for_notify and text_for_notify:
            logger.info(f"🔔 [REACTION_NOTIFY] Dispatching DM to author {author_id_for_notify} for post #{post_num} (emoji={notify_emoji}, reply_to={author_message_id_for_reply})")
            spawn_task(send_author_reaction_notification(
                author_id=author_id_for_notify,
                notify_text=text_for_notify,
                reply_to_message_id=author_message_id_for_reply,
                bot_instance=final_bot_instance
            ))

        # 2. Отложенное обновление счётчиков реакций на копиях поста
        if should_trigger_edit and final_bot_instance:
            async with pending_edit_lock:
                if post_num in pending_edit_tasks: pending_edit_tasks[post_num].cancel()
                new_task = spawn_task(execute_delayed_edit(post_num, final_bot_instance, None, None, delay=3.0))
                pending_edit_tasks[post_num] = new_task
    except Exception as e:
        logger.error(f"❌ Ошибка в handle_message_reaction: {e}")


async def apply_mimic_reaction_to_post(
    post_num: int,
    virtual_user_id: int,
    emojis: Any,
    bot_instance: Optional[Bot] = None,
    board_id: Optional[str] = None
) -> bool:
    """
    Applies a system mimic reaction to a post, saving to DB and dispatching edit:
      1. Adds virtual_user_id reaction to post_data['reactions']['users'].
      2. Syncs post_data['content']['reactions'] and updates database via update_post_content.
      3. Smoothly debounces and edits post copies across Telegram chats via spawn_task(execute_delayed_edit(...)).
      4. Publishes to 'Лучшее' channel if positive reaction threshold is reached.
    """
    if post_num <= 0:
        return False

    from reaction_mimicry_engine import filter_allowed_mimicry_emojis
    clean_emojis = filter_allowed_mimicry_emojis(emojis, max_count=1)
    if not clean_emojis:
        return False
    content_to_save = None
    effective_board_id = board_id or 'b'
    current_positive_count = 0
    human_positive_count = 0
    is_already_best = False

    async with storage_lock:
        post_data = messages_storage.get(post_num)
        if not post_data:
            try:
                db_post = await get_post_by_num(post_num)
                if db_post:
                    content_dict = db_post.get('content') if isinstance(db_post.get('content'), dict) else {}
                    reactions_dict = content_dict.get('reactions', {'users': {}})
                    post_data = {
                        'author_id': db_post.get('author_id'),
                        'timestamp': db_post.get('timestamp'),
                        'content': content_dict,
                        'reactions': reactions_dict,
                        'board_id': db_post.get('board_id', 'b'),
                        'thread_id': db_post.get('thread_id')
                    }
                    messages_storage[post_num] = post_data
            except Exception as db_err:
                logger.debug(f"[apply_mimic_reaction] Could not load post #{post_num} from DB: {db_err}")
                post_data = None

        if not post_data:
            return False

        from reaction_mimicry_worker import _is_excluded_ai_or_system_post
        if _is_excluded_ai_or_system_post(post_data) or is_rate_limit_rejection_post(post_data):
            return False

        effective_board_id = board_id or post_data.get('board_id') or 'b'

        if 'reactions' not in post_data or not isinstance(post_data.get('reactions'), dict):
            if isinstance(post_data.get('content'), dict) and 'reactions' in post_data['content']:
                post_data['reactions'] = post_data['content']['reactions']
            else:
                post_data['reactions'] = {'users': {}}

        if 'users' not in post_data['reactions'] or not isinstance(post_data['reactions']['users'], dict):
            post_data['reactions']['users'] = {}

        reactions_storage = post_data['reactions']['users']
        reactions_storage[virtual_user_id] = clean_emojis
        reactions_storage.pop(str(virtual_user_id), None)

        if isinstance(post_data.get('content'), dict):
            post_data['content']['reactions'] = post_data['reactions']

        for r_uid, u_emojis in reactions_storage.items():
            try:
                r_uid_int = int(r_uid)
                is_mimic_r = 770100001 <= r_uid_int <= 770199999
            except (TypeError, ValueError):
                is_mimic_r = False
            if isinstance(u_emojis, (list, tuple, set)):
                for em in u_emojis:
                    if em in POSITIVE_REACTIONS or em in LAUGHING_REACTIONS:
                        current_positive_count += 1
                        if not is_mimic_r:
                            human_positive_count += 1

        is_already_best = bool(post_data.get('forwarded_to_best', False))
        if isinstance(post_data.get('content'), dict):
            content_to_save = post_data['content'].copy()

    # 1. Save updated content to DB
    if content_to_save:
        try:
            await update_post_content(post_num, content_to_save)
        except Exception as upd_err:
            logger.warning(f"[apply_mimic_reaction] Failed to update post content for #{post_num}: {upd_err}")

    # 2. Economy reward / penalty with symmetric DB-backed daily caps (max 2 bonuses / 1 penalty per 24h per author)
    author_id = post_data.get('author_id')
    if author_id and author_id > 0:
        is_pos = any(em in POSITIVE_REACTIONS or em in LAUGHING_REACTIONS for em in clean_emojis)
        is_neg = any(em in NEGATIVE_REACTIONS or em in CLOWN_REACTION or em in INSULT_REACTIONS for em in clean_emojis)
        now_ts = time.time()
        from reaction_mimicry_worker import _count_recent_mimic_tx
        async with _daily_mimic_reward_lock:
            _prune_daily_mimic_author_rewards(now_ts)
            past_rewards = _daily_mimic_author_rewards.get(author_id, [])
            cleaned_rewards = [t for t in past_rewards if (now_ts - t) < 86400.0]
            past_penalties = _daily_mimic_author_penalties.get(author_id, [])
            cleaned_penalties = [t for t in past_penalties if (now_ts - t) < 86400.0]
            if is_pos and len(cleaned_rewards) < MAX_MIMIC_PAID_REACTIONS_PER_DAY:
                try:
                    db = await get_pool()
                    db_bonus_cnt = await _count_recent_mimic_tx(db, author_id, "reaction_mimicry_bonus", now_ts)
                    if (db_bonus_cnt or 0) < MAX_MIMIC_PAID_REACTIONS_PER_DAY:
                        reward_amt = random.randint(150, 300)
                        async with db_transaction(db):
                            await db.execute(
                                """
                                INSERT INTO Users (user_id, board_id, balance, reaction_reward_counter)
                                VALUES (?, ?, ?, 1)
                                ON CONFLICT(user_id, board_id) DO UPDATE SET
                                balance = balance + ?,
                                reaction_reward_counter = COALESCE(reaction_reward_counter, 0) + 1
                                """,
                                (author_id, effective_board_id, reward_amt, reward_amt)
                            )
                            await record_user_transaction(
                                db,
                                author_id,
                                reward_amt,
                                "reaction_mimicry_bonus",
                                f"Реакция анонов на пост #{post_num} ({''.join(clean_emojis)})",
                            )
                        cleaned_rewards.append(now_ts)
                        _daily_mimic_author_rewards[author_id] = cleaned_rewards
                    elif cleaned_rewards:
                        _daily_mimic_author_rewards[author_id] = cleaned_rewards
                except Exception as econ_err:
                    logger.debug(f"[apply_mimic_reaction] Reward DB error: {econ_err}")
            else:
                if cleaned_rewards:
                    _daily_mimic_author_rewards[author_id] = cleaned_rewards
                else:
                    _daily_mimic_author_rewards.pop(author_id, None)
                if is_neg and len(cleaned_penalties) < MAX_MIMIC_PENALTY_PER_DAY:
                    try:
                        db = await get_pool()
                        db_pen_cnt = await _count_recent_mimic_tx(db, author_id, "reaction_mimicry_penalty", now_ts)
                        if (db_pen_cnt or 0) < MAX_MIMIC_PENALTY_PER_DAY:
                            penalty_amt = random.randint(50, 100)
                            async with db_transaction(db):
                                async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = ?", (author_id, effective_board_id)) as cur_bal:
                                    b_row = await cur_bal.fetchone()
                                    cur_b = b_row[0] if b_row and b_row[0] else 0
                                if cur_b > 0:
                                    actual_penalty = min(penalty_amt, cur_b)
                                    deducted, _ = await deduct_user_global_balance(db, author_id, effective_board_id, actual_penalty)
                                    if deducted:
                                        cleaned_penalties.append(now_ts)
                                        _daily_mimic_author_penalties[author_id] = cleaned_penalties
                                        await record_user_transaction(
                                            db,
                                            author_id,
                                            -actual_penalty,
                                            "reaction_mimicry_penalty",
                                            f"Штраф за реакции на пост #{post_num} ({''.join(clean_emojis)})",
                                        )
                    except Exception as econ_err:
                        logger.debug(f"[apply_mimic_reaction] Penalty DB error: {econ_err}")
                elif cleaned_penalties:
                    _daily_mimic_author_penalties[author_id] = cleaned_penalties
                else:
                    _daily_mimic_author_penalties.pop(author_id, None)

    # 3. Publish to 'Лучшее' channel only if >= 2 REAL human positive reactions (mimics alone never promote!)
    from shared_state import LIKES_THRESHOLD
    best_threshold = 3 if effective_board_id and effective_board_id not in ('b',) else LIKES_THRESHOLD
    if human_positive_count >= 2 and current_positive_count >= best_threshold and not is_already_best:
        resolved_bot = bot_instance
        if not resolved_bot:
            resolved_bot = _resolve_interactive_bot(effective_board_id)
        if resolved_bot:
            try:
                from news_channel_publisher import publish_to_best_channel
                spawn_task(publish_to_best_channel(resolved_bot, effective_board_id, post_num, post_data, current_positive_count))
            except Exception as e:
                logger.warning(f"Error triggering publish_to_best_channel for #{post_num}: {e}")

    # 3. Trigger delayed edit to update reaction keyboard / message display across Telegram
    resolved_bot = bot_instance
    if not resolved_bot:
        resolved_bot = _resolve_interactive_bot(effective_board_id)
    if resolved_bot:
        async with pending_edit_lock:
            if post_num in pending_edit_tasks:
                pending_edit_tasks[post_num].cancel()
            new_task = spawn_task(execute_delayed_edit(post_num, resolved_bot, None, None, delay=3.0))
            pending_edit_tasks[post_num] = new_task

    return True


async def run_reaction_mimicry_cycle(
    candidate_posts: Optional[List[Dict[str, Any]]] = None,
    bot_instance: Optional[Bot] = None
) -> List[Dict[str, Any]]:
    """
    Executes a single reaction mimicry cycle:
      - Reads candidate posts (last 25-40).
      - Filters out ALL AI/bot/system posts, posts < 45s old, and already processed posts.
      - Randomly samples 15%-35% of eligible posts.
      - Classifies with reaction_mimicry_engine, assigns virtual anon ID, and applies reactions.
    """
    try:
        from reaction_mimicry_engine import (
            decide_post_reactions,
            get_or_assign_virtual_reactor,
            load_mimicry_state,
            save_mimicry_state,
            MAX_PROCESSED_POSTS_HISTORY
        )
    except ImportError:
        logger.warning("[reaction_mimicry] reaction_mimicry_engine not found, skipping cycle.")
        return []

    state = load_mimicry_state()
    now = time.time()

    # 1. Gather candidate posts
    raw_candidates = []
    if candidate_posts is not None:
        raw_candidates = list(candidate_posts)
    else:
        async with storage_lock:
            sorted_items = sorted(messages_storage.items(), key=lambda x: x[0], reverse=True)
            for p_num, p_data in sorted_items[:40]:
                if isinstance(p_data, dict):
                    c = dict(p_data)
                    c['post_num'] = p_num
                    raw_candidates.append(c)

        if len(raw_candidates) < 25:
            try:
                db = await get_pool()
                async with db.execute(
                    "SELECT post_num, board_id, author_id, content, timestamp FROM Posts ORDER BY post_num DESC LIMIT 40"
                ) as cur:
                    rows = await cur.fetchall()
                    existing_nums = {p.get('post_num') for p in raw_candidates}
                    for row in rows:
                        p_num = row[0]
                        if p_num not in existing_nums:
                            cnt = json.loads(row[3]) if isinstance(row[3], str) else (row[3] or {})
                            rx = cnt.get('reactions', {'users': {}})
                            raw_candidates.append({
                                'post_num': p_num,
                                'board_id': row[1] or 'b',
                                'author_id': row[2],
                                'content': cnt,
                                'reactions': rx,
                                'timestamp': row[4]
                            })
            except Exception as db_err:
                logger.debug(f"[reaction_mimicry] DB fetch fallback error: {db_err}")

    # 2. Filter posts
    excluded_boards = set(THREAD_BOARDS) | {"thread"}
    banned_users_by_board: Dict[str, Set[int]] = {}
    muted_users_by_board: Dict[str, Set[int]] = {}
    for b_key, b_val in board_data.items():
        if not isinstance(b_val, dict):
            continue
        ram_banned = b_val.get("users", {}).get("banned", set())
        if ram_banned:
            banned_users_by_board.setdefault(b_key, set()).update(ram_banned)
        for src_key in ("mutes", "shadow_mutes"):
            src_map = b_val.get(src_key, {})
            if isinstance(src_map, dict):
                for uid, exp in src_map.items():
                    exp_ts = exp.timestamp() if isinstance(exp, datetime) else (float(exp) if isinstance(exp, (int, float)) else 0.0)
                    if exp_ts > now:
                        muted_users_by_board.setdefault(b_key, set()).add(uid)
    global_banned_users = banned_users_by_board.get("ALL", set())
    global_muted_users = muted_users_by_board.get("ALL", set())

    processed_set = set(state.get("processed_post_nums", []))
    eligible = []

    for post in raw_candidates:
        p_num = post.get("post_num") or post.get("num")
        if not p_num or p_num <= 0:
            continue

        post_board = post.get("board_id") or "b"
        if post_board in excluded_boards:
            continue

        if post.get("is_shadow") or (isinstance(post.get("content"), dict) and post["content"].get("is_shadow_reject")):
            continue

        if p_num in processed_set:
            continue

        author_id_check = post.get("author_id")
        if isinstance(author_id_check, int) and author_id_check > 0:
            if (
                author_id_check in global_banned_users
                or author_id_check in banned_users_by_board.get(post_board, set())
                or author_id_check in global_muted_users
                or author_id_check in muted_users_by_board.get(post_board, set())
                or is_user_in_memory_shadow_muted(author_id_check, post_board, now_ts=now)
            ):
                continue

        # Check if virtual anon already reacted
        rx_users = {}
        if isinstance(post.get('reactions'), dict):
            rx_users = post['reactions'].get('users', {})
        elif isinstance(post.get('content'), dict) and isinstance(post['content'].get('reactions'), dict):
            rx_users = post['content']['reactions'].get('users', {})

        already_reacted_by_anon = False
        if isinstance(rx_users, dict):
            for uid in rx_users.keys():
                try:
                    if 770100001 <= int(uid) <= 770199999:
                        already_reacted_by_anon = True
                        break
                except (ValueError, TypeError):
                    pass
        if already_reacted_by_anon:
            continue

        # Check age (exclude posts < 45 seconds old)
        p_ts = post.get("timestamp")
        if isinstance(p_ts, datetime):
            p_time = p_ts.timestamp()
        elif isinstance(p_ts, (int, float)):
            p_time = float(p_ts)
        else:
            p_time = now

        if (now - p_time) < 45.0:
            continue

        # Exclude ALL AI, bot, anchor, newspaper, game, rate-limit, and system posts
        from reaction_mimicry_worker import _is_excluded_ai_or_system_post
        content_obj = post.get("content") if isinstance(post.get("content"), dict) else {}
        if _is_excluded_ai_or_system_post(post) or is_rate_limit_rejection_post(post, content_obj):
            continue

        eligible.append(post)

    if not eligible:
        return []

    # 3. Random coverage 15% - 35%
    ratio = random.uniform(0.15, 0.35)
    target_count = max(1, min(len(eligible), int(round(len(eligible) * ratio))))
    selected_posts = random.sample(eligible, target_count)

    applied_results = []
    for post in selected_posts:
        p_num = post.get("post_num") or post.get("num")
        b_id = post.get("board_id", "b")

        should_use_llm = random.random() < 0.35
        persona, emojis = await decide_post_reactions(post, use_llm=should_use_llm)
        virtual_user_id = get_or_assign_virtual_reactor(p_num, persona)

        ok = await apply_mimic_reaction_to_post(
            post_num=p_num,
            virtual_user_id=virtual_user_id,
            emojis=emojis,
            bot_instance=bot_instance,
            board_id=b_id
        )

        if ok:
            proc_list = state.setdefault("processed_post_nums", [])
            proc_list.append(p_num)
            if len(proc_list) > MAX_PROCESSED_POSTS_HISTORY:
                state["processed_post_nums"] = proc_list[-MAX_PROCESSED_POSTS_HISTORY:]

            stats = state.setdefault("persona_stats", {})
            stats[persona] = stats.get(persona, 0) + len(emojis)
            state["total_reactions_placed"] = state.get("total_reactions_placed", 0) + len(emojis)

            applied_results.append({
                "post_num": p_num,
                "board_id": b_id,
                "persona": persona,
                "virtual_user_id": virtual_user_id,
                "emojis": emojis
            })

    state["last_run_timestamp"] = now
    save_mimicry_state(state)
    logger.info(f"🎭 [reaction_mimicry] Applied reactions to {len(applied_results)} posts.")
    return applied_results


async def reaction_mimicry_worker_loop(bots_provider: Any = None):
    """
    Background worker periodically running reaction mimicry on candidate posts.
    Delegates to reaction_mimicry_worker.reaction_mimicry_worker_loop.
    """
    from reaction_mimicry_worker import reaction_mimicry_worker_loop as new_worker_loop
    await new_worker_loop(bots_provider=bots_provider)


_PERSONA_FAVORITES_TTL_SEC = 86400.0
_PERSONA_FAVORITES_MAX_ENTRIES = 500


def _prune_persona_favorites(b_data: dict[str, Any], now_ts: float | None = None) -> dict[Any, Any]:
    """Prunes persona_favorites to 24h TTL and max 500 entries while preserving dict compatibility."""
    now = time.time() if now_ts is None else float(now_ts)
    raw_favs = b_data.get('persona_favorites')
    if isinstance(raw_favs, dict):
        favs = raw_favs
    elif isinstance(raw_favs, (set, list, tuple)):
        favs = {uid: 1 for uid in raw_favs}
        b_data['persona_favorites'] = favs
    else:
        favs = {}
        b_data['persona_favorites'] = favs

    raw_ts = b_data.get('persona_favorites_ts')
    if not isinstance(raw_ts, dict):
        raw_ts = {}
        b_data['persona_favorites_ts'] = raw_ts

    # Drop orphan timestamps and backfill missing ones (recognizing raw Unix timestamps if stored directly)
    for uid in list(raw_ts.keys()):
        if uid not in favs:
            raw_ts.pop(uid, None)
    for uid, val in list(favs.items()):
        ts = raw_ts.get(uid)
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 1_000_000_000:
                raw_ts[uid] = float(val)
            else:
                raw_ts[uid] = now

    # Evict entries older than 24h
    expired = [uid for uid, ts in list(raw_ts.items()) if (now - float(ts)) >= _PERSONA_FAVORITES_TTL_SEC]
    for uid in expired:
        favs.pop(uid, None)
        raw_ts.pop(uid, None)

    # Bound total entries to max 500 (evict oldest first)
    if len(favs) > _PERSONA_FAVORITES_MAX_ENTRIES:
        excess = len(favs) - _PERSONA_FAVORITES_MAX_ENTRIES
        oldest_uids = sorted(favs.keys(), key=lambda uid: float(raw_ts.get(uid, 0.0)))[:excess]
        for uid in oldest_uids:
            favs.pop(uid, None)
            raw_ts.pop(uid, None)

    return favs


def _record_persona_favorite(b_data: dict[str, Any], user_id: int, now_ts: float | None = None) -> None:
    """Records a user reply to the bot with bounded 24h TTL and max 500 entries."""
    now = time.time() if now_ts is None else float(now_ts)
    favs = _prune_persona_favorites(b_data, now_ts=now)
    prev = favs.get(user_id, 0)
    count = prev if isinstance(prev, int) and not isinstance(prev, bool) and prev < 1_000_000_000 else 0
    favs[user_id] = count + 1
    b_data['persona_favorites_ts'][user_id] = now
    if len(favs) > _PERSONA_FAVORITES_MAX_ENTRIES:
        _prune_persona_favorites(b_data, now_ts=now)


def _is_persona_favorite(b_data: dict[str, Any], user_id: int, now_ts: float | None = None) -> bool:
    """Checks persona_favorites membership after pruning expired entries."""
    favs = _prune_persona_favorites(b_data, now_ts=now_ts)
    return user_id in favs

_last_shadow_echo_ts: dict[int, float] = {}
_SHADOW_FAKE_POST_CACHE_LIMIT = 2000
_shadow_message_to_post: dict[tuple[int, int], int] = {}
_shadow_post_to_mid: dict[tuple[int, int], int] = {}
_shadow_fake_posts: dict[tuple[int, int], dict] = {}


def _trim_shadow_fake_caches() -> None:
    while len(_shadow_message_to_post) > _SHADOW_FAKE_POST_CACHE_LIMIT:
        _shadow_message_to_post.pop(next(iter(_shadow_message_to_post)), None)
    while len(_shadow_post_to_mid) > _SHADOW_FAKE_POST_CACHE_LIMIT:
        _shadow_post_to_mid.pop(next(iter(_shadow_post_to_mid)), None)
    while len(_shadow_fake_posts) > _SHADOW_FAKE_POST_CACHE_LIMIT:
        _shadow_fake_posts.pop(next(iter(_shadow_fake_posts)), None)


def _record_shadow_fake_post(
    user_id: int,
    fake_post_num: int,
    board_id: str,
    user_content: dict,
    send_results: Any,
) -> None:
    """Tracks a shadow-rejected post strictly per-user so replies to own fake posts work."""
    stored_content = user_content.copy()
    stored_content.pop("image_bytes", None)
    stored_content.pop("voice_bytes", None)
    _shadow_fake_posts[(user_id, fake_post_num)] = {
        "author_id": user_id,
        "board_id": board_id,
        "content": stored_content,
    }
    if isinstance(send_results, list):
        for uid, item in send_results:
            if uid != user_id or item is None:
                continue
            items = item if isinstance(item, list) else [item]
            for sent_m in items:
                mid = getattr(sent_m, "message_id", None)
                if isinstance(mid, int):
                    _shadow_message_to_post[(user_id, mid)] = fake_post_num
                    _shadow_post_to_mid.setdefault((user_id, fake_post_num), mid)
    _trim_shadow_fake_caches()


def _format_shadow_text(raw_text: str) -> str:
    if not raw_text:
        return ""
    clean = sanitize_html(raw_text)
    def replacer(match):
        plain_text_quote = clean_html_tags(match.group(0))
        return f"↪️ <code>{escape_html(plain_text_quote)}</code>"
    return RE_REPLY_QUOTE_FORMAT.sub(replacer, clean)


def _extract_media_unique_meta(message: Any, media_type: Any, file_obj: Any) -> dict[str, str]:
    """Extracts JSON-safe file_unique_id and thumbnail metadata from a Telegram media object."""
    meta: dict[str, str] = {}
    if not file_obj:
        return meta
    orig_fid = getattr(file_obj, 'file_id', None)
    fuid = getattr(file_obj, 'file_unique_id', None)
    if isinstance(fuid, str) and fuid.strip():
        meta['file_unique_id'] = fuid.strip()

    m_type = str(getattr(media_type, 'value', media_type) or '').lower()
    thumb_obj = None
    if m_type == 'photo':
        photos = getattr(message, 'photo', None)
        if isinstance(photos, (list, tuple)) and len(photos) > 1:
            thumb_obj = photos[0]
    else:
        thumb_obj = getattr(file_obj, 'thumbnail', None) or getattr(file_obj, 'thumb', None)

    if thumb_obj is not None:
        tfid = getattr(thumb_obj, 'file_id', None)
        if isinstance(tfid, str) and tfid.strip() and tfid.strip() != orig_fid:
            meta['thumbnail_file_id'] = tfid.strip()
        tfuid = getattr(thumb_obj, 'file_unique_id', None)
        if isinstance(tfuid, str) and tfuid.strip() and tfuid.strip() != meta.get('file_unique_id'):
            meta['thumbnail_file_unique_id'] = tfuid.strip()
    return meta


def _build_shadow_echo_content(message: Message) -> dict:
    c_type = str(getattr(message.content_type, 'value', message.content_type)).lower()
    content = {'type': c_type}
    if c_type == 'text':
        html_val = getattr(message, 'html_text', None)
        raw_text = html_val if isinstance(html_val, str) else (message.text or "")
        content['text'] = _format_shadow_text(raw_text)
        plain_chk = (message.text if isinstance(getattr(message, 'text', None), str) else "") or ""
        if plain_chk.lower().strip().startswith(("sage", "сажа")):
            content['is_sage'] = True
    elif c_type in ['photo', 'video', 'animation', 'document', 'audio', 'voice']:
        file_obj = getattr(message, c_type, None)
        if isinstance(file_obj, list) and file_obj:
            file_obj = file_obj[-1]
        if file_obj:
            content['file_id'] = getattr(file_obj, 'file_id', None)
            content.update(_extract_media_unique_meta(message, c_type, file_obj))
            fn = getattr(file_obj, 'file_name', None)
            mt = getattr(file_obj, 'mime_type', None)
            if fn:
                content['filename'] = fn
            if mt:
                content['mime_type'] = mt
        raw_cap = _extract_caption_html(message)
        content['caption'] = _format_shadow_text(raw_cap)
        plain_chk = (message.caption if isinstance(getattr(message, 'caption', None), str) else "") or ""
        if plain_chk.lower().strip().startswith(("sage", "сажа")):
            content['is_sage'] = True
    elif c_type in ['sticker', 'video_note']:
        file_obj = getattr(message, c_type, None)
        if file_obj:
            content['file_id'] = getattr(file_obj, 'file_id', None)
            content.update(_extract_media_unique_meta(message, c_type, file_obj))
    return content


def _match_shadow_inline_reply(inline_src: str, user_id: int) -> tuple[int | None, str]:
    """Matches inline >>fake_post_num against the user's own shadow-rejected posts."""
    if not inline_src or not isinstance(inline_src, str):
        return None, inline_src
    m_fake = RE_ARCHIVE_LINK.search(inline_src)
    if not m_fake:
        return None, inline_src
    cand_str = m_fake.group(3) or m_fake.group(1) or m_fake.group(4) or m_fake.group(5) or m_fake.group(2)
    if not (cand_str and cand_str.isdecimal()):
        return None, inline_src
    cand_num = int(cand_str)
    if (user_id, cand_num) not in _shadow_fake_posts:
        return None, inline_src
    prefix_part = inline_src[:m_fake.start()].strip()
    suffix_part = inline_src[m_fake.end():].strip()
    rest_text = f"{prefix_part} {suffix_part}".strip()
    return cand_num, (rest_text if rest_text else f">>{cand_num}")


async def _resolve_shadow_reply_target(
    message: Message,
    user_id: int,
    echo_content: dict,
) -> tuple[int | None, int | None]:
    """
    Resolves (reply_to_post, reply_to_message_id) for shadow-muted messages
    from real posts, archive/inline links, OR the user's own previous fake posts.
    """
    reply_to_post: int | None = None
    reply_to_mid: int | None = None

    reply_msg = getattr(message, 'reply_to_message', None)
    raw_reply_mid = getattr(reply_msg, 'message_id', None) if reply_msg else None
    if reply_msg and isinstance(raw_reply_mid, int):
        reply_to_post = _shadow_message_to_post.get((user_id, raw_reply_mid))
        if not reply_to_post:
            chat_obj = getattr(message, 'chat', None)
            chat_id = getattr(chat_obj, 'id', None) if chat_obj else None
            try:
                reply_to_post = await resolve_reply_from_message(reply_msg, chat_id)
            except Exception:
                reply_to_post = None
        if not reply_to_post:
            try:
                from post_helpers import extract_post_num_from_message
                ext_pnum = extract_post_num_from_message(reply_msg)
                if ext_pnum and (user_id, ext_pnum) in _shadow_fake_posts:
                    reply_to_post = ext_pnum
            except Exception:
                pass
        if reply_to_post:
            reply_to_mid = raw_reply_mid

    if not reply_to_post:
        raw_txt = message.text if isinstance(getattr(message, 'text', None), str) else None
        raw_cap = message.caption if isinstance(getattr(message, 'caption', None), str) else None
        inline_src = raw_txt or raw_cap or ""
        if inline_src:
            try:
                resolved_pnum, cleaned_txt = await resolve_archive_or_inline_reply(inline_src)
            except Exception:
                resolved_pnum, cleaned_txt = None, inline_src
            if not resolved_pnum:
                resolved_pnum, cleaned_txt = _match_shadow_inline_reply(inline_src, user_id)
            if resolved_pnum:
                reply_to_post = resolved_pnum
                if 'text' in echo_content:
                    cur_html = echo_content.get('text') or ""
                    m_html = RE_ARCHIVE_LINK.search(cur_html)
                    if m_html:
                        rem_html = f"{cur_html[:m_html.start()].strip()} {cur_html[m_html.end():].strip()}".strip()
                        echo_content['text'] = _format_shadow_text(rem_html) if rem_html else _format_shadow_text(cleaned_txt)
                    else:
                        echo_content['text'] = _format_shadow_text(cleaned_txt)
                elif 'caption' in echo_content:
                    cur_html = echo_content.get('caption') or ""
                    m_html = RE_ARCHIVE_LINK.search(cur_html)
                    if m_html:
                        rem_html = f"{cur_html[:m_html.start()].strip()} {cur_html[m_html.end():].strip()}".strip()
                        echo_content['caption'] = _format_shadow_text(rem_html) if rem_html else ""
                    else:
                        echo_content['caption'] = _format_shadow_text(cleaned_txt) if cleaned_txt != f">>{resolved_pnum}" else ""

    if reply_to_post and reply_to_mid is None:
        reply_to_mid = _shadow_post_to_mid.get((user_id, reply_to_post))
        if reply_to_mid is None:
            raw_copy = post_to_messages.get(reply_to_post, {}).get(user_id)
            if raw_copy:
                reply_to_mid = raw_copy[0] if isinstance(raw_copy, list) else raw_copy

    return reply_to_post, reply_to_mid

_last_early_drop_meta: dict[tuple[str, int], tuple[str, str]] = {}


def _remember_early_drop_meta(board_id: str, user_id: int, drop_source: str, drop_reason: str) -> None:
    if len(_last_early_drop_meta) > 5000:
        _last_early_drop_meta.clear()
    _last_early_drop_meta[(board_id, user_id)] = (drop_source, drop_reason)


def _ensure_user_settings_entry(b_data: dict, user_id: int) -> dict:
    """Safely initializes a user_settings entry in RAM without clobbering existing flags."""
    settings_map = b_data.setdefault('user_settings', {})
    entry = settings_map.get(user_id)
    if not isinstance(entry, dict):
        entry = {}
        settings_map[user_id] = entry
    entry.setdefault('nsfw', False)
    if not isinstance(entry.get('hide'), set):
        entry['hide'] = set(entry.get('hide') or ())
    entry.setdefault('disable_ai_roasts', False)
    entry.setdefault('hide_ai_slop', False)
    entry.setdefault('shadow_gif', False)
    entry.setdefault('shadow_sticker', False)
    entry.setdefault('shadow_media', False)
    entry.setdefault('lie_media', False)
    entry.setdefault('is_isolated', False)
    entry.setdefault('isolation_last_toggle', 0.0)
    return entry


def _is_gif_document_message(message: Message) -> bool:
    """Detects GIF animations uploaded as document (image/gif or *.gif) to close shadow_gif bypass."""
    doc = getattr(message, 'document', None)
    if not doc:
        return False
    mime = str(getattr(doc, 'mime_type', '') or '').lower().strip()
    if mime == 'image/gif':
        return True
    fname = str(getattr(doc, 'file_name', '') or '').lower().strip()
    return fname.endswith('.gif')


async def _load_user_settings_from_db_if_missing(b_data: dict, user_id: int, board_id: str) -> dict:
    """Ensures full user_settings entry exists in RAM, lazy-loading moderation/privacy flags from SQLite."""
    settings_map = b_data.setdefault('user_settings', {})
    existing = settings_map.get(user_id)
    required_keys = ('nsfw', 'shadow_gif', 'shadow_sticker', 'shadow_media', 'lie_media', 'is_isolated')
    if isinstance(existing, dict) and all(k in existing for k in required_keys):
        return existing
    existing_keys = set(existing.keys()) if isinstance(existing, dict) else set()
    entry = _ensure_user_settings_entry(b_data, user_id)
    if not user_id or user_id <= 0:
        return entry
    try:
        import json as _json
        db = await get_pool()
        async with db.execute(
            "SELECT nsfw_spoiler, hidden_words, shadow_ban_gif, shadow_ban_sticker, "
            "shadow_ban_media, lie_media, disable_ai_roasts, COALESCE(is_isolated, 0), "
            "COALESCE(isolation_last_toggle, 0.0) "
            "FROM Users WHERE user_id = ? AND board_id = ? LIMIT 1",
            (user_id, board_id),
        ) as cur:
            row = await cur.fetchone()
        if row:
            nsfw, words_json, s_gif, s_sticker, s_media, s_lie, d_ai, is_iso, iso_toggle = row
            if 'nsfw' not in existing_keys:
                entry['nsfw'] = bool(nsfw)
            if 'hide' not in existing_keys:
                try:
                    raw_words = _json.loads(words_json) if words_json else []
                    entry['hide'] = {
                        str(w).strip().lower() for w in raw_words if str(w).strip()
                    } if isinstance(raw_words, (list, set, tuple)) else set()
                except Exception:
                    entry['hide'] = set()
            if 'shadow_gif' not in existing_keys:
                entry['shadow_gif'] = bool(s_gif)
            if 'shadow_sticker' not in existing_keys:
                entry['shadow_sticker'] = bool(s_sticker)
            if 'shadow_media' not in existing_keys:
                entry['shadow_media'] = bool(s_media)
            if 'lie_media' not in existing_keys:
                entry['lie_media'] = bool(s_lie)
            if 'disable_ai_roasts' not in existing_keys:
                entry['disable_ai_roasts'] = bool(d_ai)
            if 'hide_ai_slop' not in existing_keys:
                entry['hide_ai_slop'] = bool(d_ai)
            if 'is_isolated' not in existing_keys:
                entry['is_isolated'] = bool(is_iso)
            if 'isolation_last_toggle' not in existing_keys:
                entry['isolation_last_toggle'] = float(iso_toggle or 0.0)
        else:
            async with db.execute(
                "SELECT MAX(COALESCE(nsfw_spoiler, 0)), MAX(COALESCE(shadow_ban_gif, 0)), "
                "MAX(COALESCE(shadow_ban_sticker, 0)), MAX(COALESCE(shadow_ban_media, 0)), "
                "MAX(COALESCE(lie_media, 0)), MAX(COALESCE(disable_ai_roasts, 0)), "
                "MAX(COALESCE(is_isolated, 0)), MAX(COALESCE(isolation_last_toggle, 0.0)) "
                "FROM Users WHERE user_id = ?",
                (user_id,),
            ) as cur2:
                agg = await cur2.fetchone()
            if agg and any(agg):
                if 'nsfw' not in existing_keys:
                    entry['nsfw'] = bool(agg[0])
                if 'shadow_gif' not in existing_keys:
                    entry['shadow_gif'] = bool(agg[1])
                if 'shadow_sticker' not in existing_keys:
                    entry['shadow_sticker'] = bool(agg[2])
                if 'shadow_media' not in existing_keys:
                    entry['shadow_media'] = bool(agg[3])
                if 'lie_media' not in existing_keys:
                    entry['lie_media'] = bool(agg[4])
                if 'disable_ai_roasts' not in existing_keys:
                    entry['disable_ai_roasts'] = bool(agg[5])
                if 'hide_ai_slop' not in existing_keys:
                    entry['hide_ai_slop'] = bool(agg[5])
                if 'is_isolated' not in existing_keys:
                    entry['is_isolated'] = bool(agg[6])
                if 'isolation_last_toggle' not in existing_keys:
                    entry['isolation_last_toggle'] = float(agg[7] or 0.0)
    except Exception:
        pass
    return entry


async def _is_user_shadow_muted_early(user_id: int, board_id: str, message: Message) -> bool:
    if is_admin(user_id, board_id):
        _last_early_drop_meta.pop((board_id, user_id), None)
        return False
    now_ts = time.time()

    # 0. Fast in-memory check FIRST (< 0.01ms, ZERO DB, ZERO LOCKS)
    if is_user_in_memory_shadow_muted(user_id, board_id, now_ts=now_ts):
        _remember_early_drop_meta(board_id, user_id, "early_drop:shadow_mute", "shadow_mute (RAM)")
        return True

    now_dt = datetime.now(UTC)

    b_data = board_data.get(board_id, {})

    # 0.5. Check banned users in RAM
    if user_id in b_data.get('users', {}).get('banned', set()):
        _remember_early_drop_meta(board_id, user_id, "early_drop:banned", "users.banned")
        return True

    # 1. RAM check (board_data)
    for b_key in (board_id, 'ALL'):
        sm_dict = board_data.get(b_key, {}).get('shadow_mutes', {})
        exp = sm_dict.get(user_id)
        if exp:
            if isinstance(exp, datetime):
                if exp > now_dt:
                    set_in_memory_shadow_mute(user_id, b_key, exp.timestamp())
                    _remember_early_drop_meta(board_id, user_id, "early_drop:shadow_mute", "board_data.shadow_mutes")
                    return True
                else:
                    sm_dict.pop(user_id, None)
            elif isinstance(exp, (int, float)):
                if exp > now_ts:
                    set_in_memory_shadow_mute(user_id, b_key, float(exp))
                    _remember_early_drop_meta(board_id, user_id, "early_drop:shadow_mute", "board_data.shadow_mutes")
                    return True
                else:
                    sm_dict.pop(user_id, None)

    # 2. Content-specific shadow settings
    u_settings = await _load_user_settings_from_db_if_missing(b_data, user_id, board_id)
    c_type = str(getattr(message.content_type, 'value', message.content_type)).lower()
    is_gif_msg = (c_type == 'animation') or (c_type == 'document' and _is_gif_document_message(message))
    if is_gif_msg and u_settings.get('shadow_gif'):
        _remember_early_drop_meta(board_id, user_id, "early_drop:shadow_gif", "Users.shadow_ban_gif=1")
        return True
    if c_type == 'sticker' and u_settings.get('shadow_sticker'):
        _remember_early_drop_meta(board_id, user_id, "early_drop:shadow_sticker", "Users.shadow_ban_sticker=1")
        return True
    if c_type != 'text' and u_settings.get('shadow_media'):
        _remember_early_drop_meta(board_id, user_id, "early_drop:shadow_media", "Users.shadow_ban_media=1")
        return True

    # 3. Fast DB check (cached in aiosqlite pool, and cache into memory on hit)
    try:
        from common.database import is_shadow_muted as check_db_shadow_muted, get_shadow_mute_info
        info = await get_shadow_mute_info(user_id, board_id)
        if info.get('is_muted'):
            exp_ts = info.get('expires_at') or (now_ts + info.get('remaining_seconds', 1200.0))
            set_in_memory_shadow_mute(user_id, board_id, exp_ts)
            _remember_early_drop_meta(
                board_id,
                user_id,
                "early_drop:shadow_mute",
                str(info.get("reason") or "Mutes.shadow"),
            )
            return True
    except Exception:
        pass

    _last_early_drop_meta.pop((board_id, user_id), None)
    return False

@message_router.message(~F.media_group_id, ~(F.text.startswith("/") | F.caption.startswith("/")))
async def handle_message(message: Message, board_id: str | None, stream: str = 'ru'):
    if not getattr(message, 'from_user', None):
        return
    user_id = message.from_user.id
    if not board_id:
        logger.warning(f"🚫 [MSG DROPPED: NO_BOARD] user={user_id} bot={message.bot.id}")
        return

    # Early Shadow-Mute & Spammer Drop (bypass heavy pipeline, LLM, SQLite, thread verification, and console I/O)
    if await _is_user_shadow_muted_early(user_id, board_id, message):
        drop_source, drop_reason = _last_early_drop_meta.pop((board_id, user_id), ("early_drop", ""))
        logger.info(f"👻 [SHADOW_EARLY_DROP] user={user_id} board={board_id} type={message.content_type}")
        try:
            await message.delete()
        except Exception:
            pass
        now = time.time()
        last_echo_ts = _last_shadow_echo_ts.get(user_id, 0.0)
        delay = max(0.0, 1.5 - (now - last_echo_ts))
        _last_shadow_echo_ts[user_id] = now + delay

        if len(_last_shadow_echo_ts) > 5000:
            stale_echo = [u for u, ts in _last_shadow_echo_ts.items() if now - ts > 300.0]
            for u in stale_echo:
                _last_shadow_echo_ts.pop(u, None)
            if len(_last_shadow_echo_ts) > 5000:
                oldest_echo = sorted(_last_shadow_echo_ts.items(), key=lambda kv: kv[1])[:1000]
                for u, _ in oldest_echo:
                    _last_shadow_echo_ts.pop(u, None)

        echo_content = _build_shadow_echo_content(message)
        echo_reply_to_post, echo_reply_to_mid = await _resolve_shadow_reply_target(message, user_id, echo_content)
        shadow_ctx = shared_state.ShadowRejectContext(
            bot=message.bot,
            board_id=board_id,
            user_id=user_id,
            content=echo_content,
            reply_to_post=echo_reply_to_post,
            stream=stream,
            reply_to_message_id=echo_reply_to_mid,
            drop_source=drop_source,
            drop_reason=drop_reason,
        )
        if delay > 0.0:
            async def _delayed_shadow_echo(wait_sec: float, s_ctx: shared_state.ShadowRejectContext):
                await asyncio.sleep(wait_sec)
                await process_shadow_reject(s_ctx)
            spawn_task(_delayed_shadow_echo(delay, shadow_ctx))
        else:
            spawn_task(process_shadow_reject(shadow_ctx))
        return

    raw_content = (message.text or message.caption or "").strip()
    if raw_content.startswith("/"):
        # Команды и слэш-сообщения никогда не должны публиковаться как посты борды
        return
    log_text = safe_format_log_text(message.text or message.caption or message.content_type)
    logger.info(f"📩 [MSG RECEIVED] user={user_id} chat={message.chat.id} board={board_id} text='{log_text}'")

    if board_id in THREAD_BOARDS:
        if await ensure_user_in_valid_thread(message.bot, board_id, user_id):
            logger.warning(f"🚫 [MSG DROPPED: INVALID_THREAD] user={user_id} board={board_id}")
            try: await message.delete()
            except TelegramBadRequest: pass
            return
    b_data = board_data.get(board_id)
    if not b_data:
        return False

    is_reply_to_bot = False
    if message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.id == message.bot.id:
        is_reply_to_bot = True

    if is_reply_to_bot:
        _record_persona_favorite(b_data, user_id)

    if not is_admin(user_id, board_id):
        if message.content_type in ['photo', 'video', 'document']:
            b_data.setdefault('single_photo_counter', {}).setdefault(user_id, 0)
            if not message.media_group_id:
                b_data['single_photo_counter'][user_id] += 1
                current_count = b_data['single_photo_counter'][user_id]
                if current_count > 5:
                    b_data['single_photo_counter'][user_id] = 0
                    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
                    phrases = ALBUM_EDUCATION_PHRASES.get(lang, ALBUM_EDUCATION_PHRASES['ru'])
                    edu_text = random.choice(phrases)
                    try:
                        sent = await message.answer(edu_text)
                        spawn_task(delete_message_after_delay(sent, 20))
                    except Exception: pass
            else:
                b_data['single_photo_counter'][user_id] = 0
        elif message.content_type == 'text':
            b_data.setdefault('single_photo_counter', {})
            b_data['single_photo_counter'][user_id] = 0
    try:
        if message.content_type == 'dice':
            try:
                await message.delete()
            except Exception:
                pass
            last_insult_time = b_data.get('last_roll_time', {}).get(user_id, 0)
            now = time.time()
            if now - last_insult_time > 5:
                lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
                if lang == 'en':
                    phrases = CASINO_FUCK_OFF_PHRASES_EN
                elif lang == 'jp':
                    phrases = CASINO_FUCK_OFF_PHRASES_JP
                else:
                    phrases = CASINO_FUCK_OFF_PHRASES
                fuck_off_text = random.choice(phrases)
                try:
                    sent_msg = await message.answer(fuck_off_text)
                    spawn_task(delete_message_after_delay(sent_msg, 7))
                    b_data.setdefault('last_roll_time', {})[user_id] = now
                except Exception:
                    pass
            return
        # Silently drop Telegram service messages without cluttering error logs
        service_types = {
            'new_chat_members', 'left_chat_member', 'new_chat_title',
            'new_chat_photo', 'delete_chat_photo', 'group_chat_created',
            'supergroup_chat_created', 'channel_chat_created', 'pinned_message'
        }
        raw_content_type = str(getattr(message.content_type, 'value', message.content_type)).lower()
        if raw_content_type in service_types:
            try:
                await message.delete()
            except Exception:
                pass
            return

        supported_types = ['text', 'photo', 'video', 'animation', 'document', 'audio', 'voice', 'sticker', 'video_note']
        if message.content_type not in supported_types:
            logger.warning(f"🚫 [MSG DROPPED: UNSUPPORTED_TYPE] user={user_id} board={board_id} type={message.content_type}")
            try:
                await message.delete()
            except Exception:
                pass
            return
        text_for_check = re.sub(r'[\u200b-\u200d\u2060\ufeff]', '', message.text or '').strip()
        if message.content_type == 'text' and not text_for_check:
            logger.warning(f"🚫 [MSG DROPPED: EMPTY_TEXT] user={user_id} board={board_id}")
            try:
                await message.delete()
            except (TelegramBadRequest, TelegramForbiddenError, Exception):
                pass
            return

        # Exploit Sticker Guard ('Сдохбин' / Lottie crash protection)
        if message.content_type == 'sticker' and message.sticker:
            from common.lottie_guard import is_sticker_safe
            is_safe, guard_reason = await is_sticker_safe(message.bot, message.sticker)
            if not is_safe:
                try:
                    await message.delete()
                except Exception:
                    pass
                try:
                    main.runtime_logger.warning(
                        f"🚨 [CRASH_STICKER_BLOCKED] Dropped exploit sticker {message.sticker.file_id} "
                        f"(uid={getattr(message.sticker, 'file_unique_id', '')}) from user {user_id}: {guard_reason}"
                    )
                except Exception:
                    pass
                if not is_admin(user_id, board_id):
                    try:
                        db_st = await get_pool()
                        async with db_transaction(db_st):
                            await db_st.execute("UPDATE Users SET shadow_ban_sticker = 1 WHERE user_id = ?", (user_id,))
                        _ensure_user_settings_entry(b_data, user_id)['shadow_sticker'] = True
                        from common.database import apply_shadow_mute, log_global_event
                        st_exp = await apply_shadow_mute(user_id, board_id, duration_seconds=1200.0, reason=f"Эксплойт-стикер Lottie: {guard_reason}", is_exponential=False)
                        spawn_task(log_global_event('bot', f"🚨 EXPLOIT STICKER: Пользователю {user_id} выдан шедоумут 20м + запрет стикеров ({guard_reason})"))
                        from extreme_defense_engine import send_auto_snitch_alert
                        exp_str = f"Истекает: {datetime.fromtimestamp(st_exp, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}" if st_exp else ""
                        spawn_task(send_auto_snitch_alert(
                            bot=message.bot,
                            user_id=user_id,
                            board_id=board_id,
                            post_num=None,
                            reason=f"Краш/эксплойт стикер Lottie: {guard_reason}",
                            details=f"file_id={message.sticker.file_id[:40]}",
                            extra_info=exp_str
                        ))
                    except Exception as st_err:
                        logger.error(
                            "🚨 [CRASH_STICKER_PENALTY_FAILED] user=%s board=%s reason=%s err=%s",
                            user_id, board_id, guard_reason, st_err, exc_info=True,
                        )
                return

        if not is_admin(user_id, board_id):
            if user_id in b_data['users']['banned']:
                logger.warning(f"🚫 [MSG DROPPED: BANNED_USER] user={user_id} board={board_id}")
                try:
                    await message.delete()
                except (TelegramBadRequest, TelegramForbiddenError, Exception): pass
                return
            mute_until = b_data.get('mutes', {}).get(user_id)
            if mute_until and mute_until > datetime.now(UTC):
                logger.warning(f"🚫 [MSG DROPPED: MUTE_ACTIVE] user={user_id} board={board_id} mute_until={mute_until}")
                try:
                    await message.delete()
                except (TelegramBadRequest, TelegramForbiddenError, Exception): pass

                last_warn = b_data.get('last_mute_warn', {}).get(user_id, 0)
                now_ts = time.time()
                if now_ts - last_warn > 15:
                    b_data.setdefault('last_mute_warn', {})[user_id] = now_ts
                    rem = mute_until - datetime.now(UTC)
                    rem_seconds = max(0, int(rem.total_seconds()))
                    rem_h, rem_m = divmod(rem_seconds // 60, 60)
                    if rem_h > 0:
                        time_str = f"{rem_h}ч {rem_m}мин"
                    elif rem_m > 0:
                        time_str = f"{rem_m} мин"
                    else:
                        time_str = f"{rem_seconds} сек"

                    from common.debuff_phrases import get_mute_warn_text
                    warn_text = get_mute_warn_text(time_str)
                    try:
                        sent = await message.answer(warn_text, parse_mode="HTML")
                        spawn_task(delete_message_after_delay(sent, 10))
                    except Exception:
                        pass
                return
            elif mute_until:
                b_data.setdefault('mutes', {}).pop(user_id, None)

        # Check repost spam from public channels (exempt on /sex/ where content is forwarded from channels)
        if board_id != "sex" and not is_admin(user_id, board_id):
            from common.spam_filter import is_repost_from_public, check_repost_spam_async
            if is_repost_from_public(message, message.bot):
                is_repost_blocked, toxic_response, mute_exp = await check_repost_spam_async(
                    user_id, message, board_id=board_id, auto_apply_mute=True, bot_instance=message.bot
                )
                if is_repost_blocked:
                    logger.warning(
                        f"👻 [REPOST_SPAM_SHADOW_DIVERTED] user={user_id} board={board_id} mute_exp={mute_exp}: {toxic_response}"
                    )
                    try:
                        await message.delete()
                    except Exception:
                        pass
                    if not mute_exp or mute_exp <= 0.0:
                        if toxic_response:
                            try:
                                from common.shadow_reject_store import record_shadow_reject_log
                                spawn_task(record_shadow_reject_log(
                                    user_id=user_id,
                                    board_id=board_id,
                                    content=_build_shadow_echo_content(message),
                                    drop_source="repost_spam:silent_drop",
                                    drop_reason=str(toxic_response),
                                ))
                            except Exception:
                                pass
                        return
                    try:
                        from common.database import log_global_event
                        from extreme_defense_engine import send_auto_snitch_alert
                        spawn_task(log_global_event('bot', f"🚫 REPOST SPAM: Авто-шедоумут юзера {user_id} на /{board_id}/: {toxic_response}"))
                        exp_str = f"Автомут: ~2 мин (Истекает: {datetime.fromtimestamp(mute_exp, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')})"
                        spawn_task(send_auto_snitch_alert(
                            bot=message.bot,
                            user_id=user_id,
                            board_id=board_id,
                            post_num=None,
                            reason="Авто-шедоумут за спам репостами из пабликов",
                            details=(message.text or message.caption or "(Репост из канала)")[:250],
                            extra_info=exp_str
                        ))
                    except Exception:
                        pass
                    reply_to_post = None
                    reply_to_mid = None
                    if message.reply_to_message and isinstance(getattr(message.reply_to_message, 'message_id', None), int):
                        reply_to_mid = message.reply_to_message.message_id
                        try:
                            reply_to_post = await resolve_reply_from_message(message.reply_to_message, message.chat.id)
                        except Exception:
                            pass
                    c_type = message.content_type
                    c_dict = {'type': c_type, 'is_forward': True}
                    if c_type == 'text':
                        c_dict['text'] = message.text or ""
                    elif c_type in ['photo', 'video', 'document', 'animation', 'audio', 'voice', 'video_note']:
                        file_obj = getattr(message, c_type, None)
                        if isinstance(file_obj, list) and file_obj:
                            file_obj = file_obj[-1]
                        c_dict['file_id'] = getattr(file_obj, 'file_id', '') if file_obj else ''
                        if file_obj:
                            c_dict.update(_extract_media_unique_meta(message, c_type, file_obj))
                        if message.caption:
                            c_dict['caption'] = message.caption
                    await process_shadow_reject(shared_state.ShadowRejectContext(
                        bot=message.bot,
                        board_id=board_id,
                        user_id=user_id,
                        content=c_dict,
                        reply_to_post=reply_to_post,
                        stream=stream,
                        reply_to_message_id=reply_to_mid if reply_to_post else None,
                        drop_source="repost_spam",
                        drop_reason=str(toxic_response or "repost_spam"),
                    ))
                    return

        cursed_text_override = None
        if not is_admin(user_id, board_id) and (message.content_type == 'text' or (message.caption and message.content_type in ['photo', 'video', 'document', 'animation', 'audio', 'voice'])):
            db_p = await get_pool()
            c_items = await _get_user_active_items(db_p, user_id, board_id)
            now_curr = time.time()
            if len(_LAST_DEBUFF_LLM_TS) > 2000:
                cutoff_dl = now_curr - 300.0
                for dk, dts in list(_LAST_DEBUFF_LLM_TS.items()):
                    if dts < cutoff_dl:
                        _LAST_DEBUFF_LLM_TS.pop(dk, None)
            can_call_llm = (now_curr - _LAST_DEBUFF_LLM_TS.get(user_id, 0.0) >= 4.0)

            raw_text = (message.text or message.caption or "").strip()
            # Вызываем LLM только на осмысленный текст (>= 5 символов, не голая ссылка/цитата/эмодзи)
            is_meaningful_text = _is_meaningful_debuff_text(raw_text)

            if c_items.get("cursed_until", 0) > now_curr:
                original_text = raw_text
                rewritten = _get_debuff_llm_cache("cursed", original_text, now_curr) if is_meaningful_text else None
                if not rewritten and can_call_llm and is_meaningful_text:
                    _LAST_DEBUFF_LLM_TS[user_id] = now_curr
                    from summarize import dispatch_llm_completion
                    prompt = "Перепиши этот текст от лица человека, у которого прямо во время речи начался взрывной понос. Прерывай предложения многоточиями, вставляй крики боли (ААА, БЛЯЯ, УУУФ), звуки бульканья в животе (БУРЛК-БУРЛК) и панику. Обязательно сохрани изначальный смысл текста, но пропусти его через призму невыносимой боли в животе и попыток сдержать кал. Пиши грязно, сыро, без ИИ-шаблонов. Текст жертвы:"
                    try:
                        rewritten = await asyncio.wait_for(dispatch_llm_completion(prompt, original_text, model_preference="fast"), timeout=30.0)
                        if rewritten:
                            if len(rewritten) > 1000:
                                rewritten = rewritten[:1000]
                            _set_debuff_llm_cache("cursed", original_text, rewritten, now_curr)
                    except Exception:
                        rewritten = None

                if not rewritten:
                    farts = ["БУРЛК-БУРЛК...", "ПФФФРТ...", "БЛЯЯЯЯ!", "УУУФ...", "АААА ТЕРПЕТЬ НЕТ СИЛ!"]
                    f1 = random.choice(farts)
                    f2 = random.choice(farts)
                    rewritten = f"{f1} {original_text} ... {f2}" if original_text else f"{f1} {f2}"

                try: await message.delete()
                except Exception: pass

                cursed_text_override = f"🚽 [ПРОКЛЯТЫЙ ПОНОСОМ]\n{rewritten}"

            if c_items.get("schizo_pill_until", 0) > now_curr and not cursed_text_override:
                original_text = raw_text
                rewritten = _get_debuff_llm_cache("schizo", original_text, now_curr) if is_meaningful_text else None
                if not rewritten and can_call_llm and is_meaningful_text:
                    _LAST_DEBUFF_LLM_TS[user_id] = now_curr
                    from summarize import dispatch_llm_completion
                    prompt = "Перепиши этот текст от лица абсолютно поехавшего шизофреника, конспиролога и параноика. Везде заговоры, рептилоиды, ЦРУ, излучение от вышек 5G и массоны. Перескакивай с мысли на мысль, пиши капсом случайные СЛОВА, используй много восклицательных знаков и вопросов. Сохрани изначальный смысл текста, но пропусти его через шизофазию и паранойю. Текст пациента:"
                    try:
                        rewritten = await asyncio.wait_for(dispatch_llm_completion(prompt, original_text, model_preference="fast"), timeout=30.0)
                        if rewritten:
                            if len(rewritten) > 1000:
                                rewritten = rewritten[:1000]
                            _set_debuff_llm_cache("schizo", original_text, rewritten, now_curr)
                    except Exception:
                        rewritten = None

                if not rewritten:
                    schizo_tags = ["ОНИ СЛЕДЯТ ЗА МНОЙ!!", "ВЫШКИ 5G ОБЛУЧАЮТ!!", "РЕПТИЛОИДЫ КРУГОМ!!", "ШИЗОФАЗИЯ!!"]
                    s1 = random.choice(schizo_tags)
                    s2 = random.choice(schizo_tags)
                    rewritten = f"{s1} {original_text} {s2}" if original_text else f"{s1} {s2}"

                try: await message.delete()
                except Exception: pass

                cursed_text_override = f"👽 [ШИЗО-ТАБЛЕТКА]\n{rewritten}"


        b_data.setdefault('last_activity', {})[user_id] = datetime.now(UTC)
        users_map = b_data.setdefault('users', {'active': set(), 'banned': set()})
        if user_id not in users_map.setdefault('active', set()):
            users_map['active'].add(user_id)
            await _load_user_settings_from_db_if_missing(b_data, user_id, board_id)
            try:
                await asyncio.wait_for(add_or_activate_user(user_id, board_id), timeout=3.0)
                logger.info(f"✅ [{board_id}] Добавлен новый пользователь: ID {user_id}")
            except Exception as e:
                logger.warning(f"⚠️ [{board_id}] Ошибка добавления пользователя {user_id}: {e}")
        if board_id != 'trash':
            spam_res = await check_spam(user_id, message, board_id)
            if spam_res == "DROP":
                return
            elif not spam_res:
                msg_type = message.content_type
                if msg_type in ['photo', 'video', 'document'] and message.caption:
                    msg_type = 'text'
                await apply_penalty(message.bot, user_id, msg_type, board_id)

        import troll_phrases
        if random.random() < 0.0075:
            phrase = troll_phrases.get_random_troll_phrase()
            try:
                spawn_task(message.answer(phrase))
            except Exception:
                pass

        is_sage = False
        h_val = getattr(message, 'html_text', None)
        if isinstance(getattr(message, 'text', None), str) and message.text:
            html_text_content = h_val if isinstance(h_val, str) and h_val else message.text
        elif isinstance(getattr(message, 'caption', None), str) and message.caption:
            html_text_content = h_val if isinstance(h_val, str) and h_val else message.caption
        else:
            html_text_content = (h_val if isinstance(h_val, str) else "") or ""
        plain_text_check = (message.text or message.caption or "").lower().strip()
        if plain_text_check.startswith("sage") or plain_text_check.startswith("сажа"):
            is_sage = True
        def replacer(match):
            plain_text_quote = clean_html_tags(match.group(0))
            return f"↪️ <code>{escape_html(plain_text_quote)}</code>"
    except (TelegramBadRequest, TelegramForbiddenError) as tg_err:
        logger.warning("🚫 [MSG DROPPED: TG_ERR] user=%s board=%s err=%s", user_id, board_id, tg_err)
        try:
            from common.user_action_log import log_user_action_bg
            log_user_action_bg(user_id, "error", board_id=board_id or "", status="failed", detail=f"{type(tg_err).__name__}: {tg_err}")
        except Exception:
            pass
        return
    except Exception as e:
        logger.error(f"Error in handle_message: {e}", exc_info=True)
        try:
            from common.user_action_log import log_user_action_bg
            log_user_action_bg(user_id, "error", board_id=board_id or "", status="failed", detail=f"{type(e).__name__}: {e}")
        except Exception:
            pass
        return
    # Собираем текст для поиска мульти-ответов из текста или подписи к медиа (с сохранением HTML-сущностей)
    input_text = cursed_text_override if cursed_text_override else (html_text_content if html_text_content else (message.text or message.caption or ""))
    multi_reply_blocks, limit_hit = _parse_and_split_multi_replies(input_text)

    shadow_reason = ""
    from common.database import is_shadow_muted as check_db_shadow_muted, get_shadow_mute_info
    if is_user_in_memory_shadow_muted(user_id, board_id):
        is_shadow_muted = not is_admin(user_id, board_id)
        if is_shadow_muted:
            shadow_reason = "shadow_mute (RAM)"
    else:
        db_sm_info = await get_shadow_mute_info(user_id, board_id)
        db_sm = bool(db_sm_info.get('is_muted'))
        if db_sm:
            exp_ts = db_sm_info.get('expires_at') or (time.time() + float(db_sm_info.get('remaining_seconds') or 1200.0))
            set_in_memory_shadow_mute(user_id, board_id, exp_ts)
            shadow_reason = str(db_sm_info.get('reason') or "Mutes.shadow")
        ram_sm = bool(user_id in b_data.get('shadow_mutes', {}) and b_data['shadow_mutes'][user_id] > datetime.now(UTC))
        is_shadow_muted = (not is_admin(user_id, board_id) and (ram_sm or db_sm))
        if is_shadow_muted and not shadow_reason:
            shadow_reason = "board_data.shadow_mutes"

    if multi_reply_blocks:
        try: await message.delete()
        except TelegramBadRequest: pass

        # Предварительно извлекаем данные о медиа, если они есть
        media_type = message.content_type if message.content_type != 'text' else None
        media_file_id = None
        media_unique_id = None
        media_meta = {}
        if media_type:
            file_obj = getattr(message, media_type)
            if isinstance(file_obj, list):
                file_obj = file_obj[-1]
            media_file_id = file_obj.file_id
            media_meta.update(_extract_media_unique_meta(message, media_type, file_obj))
            media_unique_id = media_meta.get('file_unique_id') or getattr(file_obj, 'file_unique_id', None)
            file_name = getattr(file_obj, 'file_name', None)
            mime_type = getattr(file_obj, 'mime_type', None)
            if file_name:
                media_meta['filename'] = file_name
            if mime_type:
                media_meta['mime_type'] = mime_type

        multi_repost_count = 1
        multi_repost_registered = False
        multi_repost_backfilled = False
        missing_targets = []
        sent_media_in_multi = False
        multi_cyberchad_triggered = False
        multi_persona_triggered = False
        multi_anchor_ticked = False
        for i, (post_num_to_reply, text_chunk) in enumerate(multi_reply_blocks):
            # Проверяем существование поста (сначала в RAM, потом в БД)
            post_exists = post_num_to_reply in messages_storage
            if not post_exists:
                if await get_post_by_num(post_num_to_reply):
                    post_exists = True

            if not post_exists:
                missing_targets.append(post_num_to_reply)
                continue

            formatted_chunk = RE_REPLY_QUOTE_FORMAT.sub(replacer, sanitize_html(text_chunk))

            # Прикрепляем медиа к первому валидному посту в цепочке ответов, остальные — текст
            attached_media_here = False
            if not sent_media_in_multi and media_type:
                content = {'type': media_type, 'file_id': media_file_id, 'caption': formatted_chunk}
                content.update(media_meta)
                sent_media_in_multi = True
                attached_media_here = True
            else:
                content = {'type': 'text', 'text': formatted_chunk}
            quote_info = await build_quick_quote_info(post_num_to_reply)
            if quote_info:
                content['quote_info'] = quote_info

            if is_sage: content['is_sage'] = True

            chunk_shadow_muted = is_shadow_muted
            chunk_drop_source = "multi_reply:shadow_mute" if chunk_shadow_muted else ""
            chunk_drop_reason = shadow_reason if chunk_shadow_muted else ""
            if not chunk_shadow_muted and text_chunk and not is_admin(user_id, board_id):
                if is_spam_filtered(text_chunk, board_id, user_id, include_links=False):
                    chunk_shadow_muted = True
                    chunk_drop_source = "multi_reply:spam_filter"
                    chunk_drop_reason = "is_spam_filtered"
                else:
                    spawn_task(check_and_send_contextual_reply(message.bot, user_id, text_chunk, board_id, stream=stream))
            elif not chunk_shadow_muted and text_chunk:
                spawn_task(check_and_send_contextual_reply(message.bot, user_id, text_chunk, board_id, stream=stream))

            if attached_media_here and media_unique_id and not chunk_shadow_muted and not multi_repost_registered:
                from common.database import register_media_repost
                multi_repost_count = await register_media_repost(board_id, media_unique_id, file_id=media_file_id)
                multi_repost_registered = True
                if multi_repost_count > 1:
                    content['repost_count'] = multi_repost_count

            if chunk_shadow_muted:
                logger.info(f"👻 [MULTI_REPLY: SHADOW_MUTE] user={user_id} board={board_id} reply_to={post_num_to_reply}")
                multi_reply_mid = (
                    message.reply_to_message.message_id
                    if (message.reply_to_message and isinstance(getattr(message.reply_to_message, 'message_id', None), int) and i == 0)
                    else None
                )
                await process_shadow_reject(shared_state.ShadowRejectContext(
                    bot=message.bot,
                    board_id=board_id,
                    user_id=user_id,
                    content=content,
                    reply_to_post=post_num_to_reply,
                    stream=stream,
                    reply_to_message_id=multi_reply_mid,
                    drop_source=chunk_drop_source,
                    drop_reason=chunk_drop_reason,
                ))
            else:
                post_num = await process_new_post(shared_state.NewPostParams(
                    bot_instance=message.bot,
                    board_id=board_id,
                    user_id=user_id,
                    content=content,
                    reply_to_post=post_num_to_reply,
                    is_shadow_muted=False,
                    stream=stream,
                    reply_to_message_id=message.reply_to_message.message_id if (message.reply_to_message and i == 0) else None,
                    chat_type=getattr(message.chat, 'type', 'private') or 'private'
                ))
                if not post_num:
                    logger.error(f"❌ [MULTI_REPLY: PROCESS_NEW_POST_FAILED] user={user_id} board={board_id} reply_to={post_num_to_reply}")
                if post_num:
                    if post_num_to_reply and user_id > 0 and i == 0:
                        spawn_task(_maybe_send_hot_argument_battle_nudge(
                            message.bot,
                            board_id,
                            user_id,
                            post_num_to_reply,
                            post_num,
                        ))
                    if multi_repost_registered and not multi_repost_backfilled and media_unique_id:
                        from common.database import register_media_repost
                        await register_media_repost(
                            board_id,
                            media_unique_id,
                            post_num=post_num,
                            file_id=media_file_id,
                            increment=False,
                        )
                        multi_repost_backfilled = True
                    chunk_direct_candidate = False
                    if text_chunk and board_id != 'trash':
                        _mc_cand, _mc_reason, _ = pre_gate_cyberchad_candidate(
                            text_chunk,
                            user_id=user_id,
                            board_id=board_id,
                            reply_to_post=post_num_to_reply,
                            parent_is_ai=bool(is_reply_to_bot),
                            has_media_desc=False,
                            recent_fight_active=False,
                            self_post_num=post_num,
                        )
                        chunk_direct_candidate = _mc_cand and _mc_reason in (
                            "reply_to_ai", "soft_alias", "reply_call_or_question"
                        )
                    if (
                        not multi_cyberchad_triggered
                        and text_chunk
                        and board_id != 'trash'
                        and user_id > 0
                        and not getattr(message.from_user, 'is_bot', False)
                    ):
                        multi_cyberchad_triggered = True
                        spawn_task(trigger_cyberchad_with_rate_limit(
                            message.bot, board_id, user_id, text_chunk,
                            post_num=post_num, reply_to_post=post_num_to_reply, stream=stream,
                            has_media=bool(attached_media_here)
                        ))
                    should_reply = False
                    if not multi_persona_triggered and not is_reply_to_bot and not chunk_direct_candidate:
                        chunk_worthy, _ = is_target_worthy_for_spontaneous(text_chunk, has_media_desc=False)
                        if chunk_worthy and not _is_pure_url_or_promo_spam(text_chunk) and can_fire_spontaneous(board_id, user_id)[0]:
                            _mc_p_cnt = await _get_user_board_post_count_fast(user_id, board_id)
                            if _mc_p_cnt is None or _mc_p_cnt >= 3:
                                if _is_persona_favorite(b_data, user_id):
                                    now_t_fav = time.time()
                                    # Фавориты Чеда (multi-reply): 4.0% (ограничено общим бюджетом 20m/40m, 3/час)
                                    if (now_t_fav - last_persona_board_ts.get(board_id, 0) >= 120.0) and random.random() < 0.04:
                                        should_reply = True
                                else:
                                    # Глобальный пассивный тригер: 2.5%
                                    now_t_glob = time.time()
                                    if (now_t_glob - last_persona_board_ts.get(board_id, 0) >= 180.0) and random.random() < 0.025:
                                        should_reply = True
                    if should_reply:
                        multi_persona_triggered = True
                        last_persona_board_ts[board_id] = time.time()  # race guard
                        text_payload = text_chunk or f"[{message.content_type}]"
                        photo_id = message.photo[-1].file_id if getattr(message, 'photo', None) else None
                        spawn_task(schedule_persona_reply(message.bot, board_id, post_num, text_payload, stream, is_admin_trigger=False, photo_file_id=photo_id, is_dialogue=False))
                    # --- THE ANCHOR (Мудрый Чед) ---
                    if not multi_anchor_ticked:
                        multi_anchor_ticked = True
                        from anchor_bot import anchor_tick, trigger_anchor_post
                        if board_id != 'trash' and anchor_tick(board_id):
                            spawn_task(trigger_anchor_post(message.bot, board_id, stream))
            await asyncio.sleep(0.33)

        if missing_targets and not is_shadow_muted and getattr(getattr(message, 'chat', None), 'type', None) == 'private':
            try:
                targets_str = ", ".join(f"#{p}" for p in missing_targets)
                warn_msg = await message.bot.send_message(
                    user_id,
                    f"⚠️ Не удалось найти пост(ы) {targets_str} в базе (возможно, удалены).",
                    disable_notification=True,
                )
                spawn_task(delete_message_after_delay(message.bot, user_id, warn_msg.message_id, 8))
            except Exception as _miss_err:
                logger.debug("Could not send missing multi-reply hint to %s: %s", user_id, _miss_err)

        if limit_hit:
            try:
                limit_text = (
                    "Replies limit reached (3 max)."
                    if board_id == 'int' or stream == 'en'
                    else ("返信上限に達しました（最大3件）。" if stream == 'jp' else "⚠️ Лимит мульти-ответов (максимум 3 за раз).")
                )
                await message.bot.send_message(user_id, limit_text, disable_notification=True)
            except TelegramForbiddenError:
                try:
                    if hasattr(main, 'purge_users_from_board_ram'):
                        await main.purge_users_from_board_ram(board_id, [user_id])
                except Exception:
                    pass
            except TelegramBadRequest as e:
                logger.warning("TelegramBadRequest sending limit_hit to user %s: %s", user_id, e)
            except TelegramRetryAfter as e:
                await asyncio.sleep(float(getattr(e, "retry_after", 5) or 5) + 1.0)
            except Exception as e:
                logger.exception("Failed to send limit_hit message to %s: %s", user_id, e)
        return
    # Проверка текстового ответа на дуэль (без слеша)
    if message.reply_to_message and message.text:
        text_clean = message.text.lower().strip()
        if text_clean in ("accept", "принять", "yes", "да", "ok", "ок", "+"):
            reply_msg_id = message.reply_to_message.message_id
            now = time.time()
            found_ch = None
            for ch_id, duel in list(_active_duels.items()):
                if duel.get("msg_id") == reply_msg_id and duel["board_id"] == board_id and now - duel["ts"] < _DUEL_TIMEOUT:
                    found_ch = ch_id
                    break
            if found_ch:
                try: await message.delete()
                except Exception: pass
                await accept_duel_logic(message, found_ch, board_id)
                return

        elif text_clean in ("decl", "отклонить", "no", "нет", "-"):
            reply_msg_id = message.reply_to_message.message_id
            now = time.time()
            found_ch = None
            for ch_id, duel in list(_active_duels.items()):
                if duel.get("msg_id") == reply_msg_id and duel["board_id"] == board_id and now - duel["ts"] < _DUEL_TIMEOUT:
                    found_ch = ch_id
                    break
            if found_ch:
                try: await message.delete()
                except Exception: pass
                await decline_duel_logic(message, found_ch)
                return

    try: await message.delete()
    except TelegramBadRequest: pass
    reply_to_post = None
    if message.reply_to_message:
        raw_rmid = getattr(message.reply_to_message, 'message_id', None)
        if isinstance(raw_rmid, int):
            reply_to_post = _shadow_message_to_post.get((user_id, raw_rmid))
        if not reply_to_post:
            reply_to_post = await resolve_reply_from_message(message.reply_to_message, message.chat.id)
        if not reply_to_post and not is_shadow_muted and getattr(getattr(message, 'chat', None), 'type', None) == 'private':
            try:
                from post_helpers import extract_post_num_from_message
                stale_pnum = extract_post_num_from_message(message.reply_to_message)
                if stale_pnum:
                    warn_msg = await message.bot.send_message(
                        user_id,
                        f"ℹ️ Пост #{stale_pnum} не найден в базе (возможно, удалён) — отправлено как обычный пост.",
                        disable_notification=True,
                    )
                    spawn_task(delete_message_after_delay(message.bot, user_id, warn_msg.message_id, 8))
            except Exception as _stale_err:
                logger.debug("Could not notify stale reply target: %s", _stale_err)
    is_fwd_bot = is_forwarded_from_bot(message, message.bot)
    is_fwd_msg = is_forward_message(message)
    is_forward = is_fwd_bot or is_fwd_msg

    content = {'type': message.content_type}
    if is_forward:
        content['is_forward'] = True
    text_for_corpus = None
    # file_unique_id из апдейта Telegram — основа определения баяна.
    # Ничего не качаем и не хешируем, просто читаем готовое поле.
    _media_unique_id = None
    if message.content_type == 'text':
        if cursed_text_override:
            safe_html_text = sanitize_html(cursed_text_override)
            text_for_corpus = cursed_text_override
        else:
            text_for_corpus = message.text
            html_val = getattr(message, 'html_text', None)
            raw_text_html = html_val if isinstance(html_val, str) else (message.text or "")
            safe_html_text = sanitize_html(raw_text_html)
            if is_forward or contains_board_post_header(safe_html_text):
                safe_html_text = format_forwarded_quote(safe_html_text, is_forward=is_forward)
        content.update({'text': safe_html_text})
    elif message.content_type in ['photo', 'video', 'animation', 'document', 'audio', 'voice']:
        file_id_obj = getattr(message, message.content_type, [])
        if isinstance(file_id_obj, list): file_id_obj = file_id_obj[-1]
        if cursed_text_override:
            safe_caption_html = sanitize_html(cursed_text_override)
            text_for_corpus = cursed_text_override
        else:
            text_for_corpus = message.caption
            raw_caption_html = _extract_caption_html(message)
            safe_caption_html = sanitize_html(raw_caption_html)
            if safe_caption_html and (is_forward or contains_board_post_header(safe_caption_html)):
                safe_caption_html = format_forwarded_quote(safe_caption_html, is_forward=is_forward)
        content.update({'file_id': file_id_obj.file_id, 'caption': safe_caption_html})
        content.update(_extract_media_unique_meta(message, message.content_type, file_id_obj))
        _media_unique_id = content.get('file_unique_id') or getattr(file_id_obj, 'file_unique_id', None)
        file_name = getattr(file_id_obj, 'file_name', None)
        mime_type = getattr(file_id_obj, 'mime_type', None)
        if file_name:
            content['filename'] = file_name
        if mime_type:
            content['mime_type'] = mime_type
    elif message.content_type in ['sticker', 'video_note']:
        file_id_obj = getattr(message, message.content_type)
        content.update({'file_id': file_id_obj.file_id})
        content.update(_extract_media_unique_meta(message, message.content_type, file_id_obj))
        _media_unique_id = content.get('file_unique_id') or getattr(file_id_obj, 'file_unique_id', None)
        if message.content_type == 'sticker' and message.sticker.emoji:
             text_for_corpus = message.sticker.emoji

    if not reply_to_post and text_for_corpus:
        resolved_pnum, cleaned_corpus_text = await resolve_archive_or_inline_reply(text_for_corpus)
        if not resolved_pnum and is_shadow_muted:
            resolved_pnum, cleaned_corpus_text = _match_shadow_inline_reply(text_for_corpus, user_id)
        if resolved_pnum:
            reply_to_post = resolved_pnum
            text_for_corpus = cleaned_corpus_text
            if message.content_type == 'text':
                cur_html = content.get('text') or ""
                m_html = RE_ARCHIVE_LINK.search(cur_html)
                if m_html:
                    rem_html = f"{cur_html[:m_html.start()].strip()} {cur_html[m_html.end():].strip()}".strip()
                    content['text'] = sanitize_html(rem_html) if rem_html else sanitize_html(cleaned_corpus_text)
                else:
                    content['text'] = sanitize_html(cleaned_corpus_text)
            elif 'caption' in content:
                cur_html = content.get('caption') or ""
                m_html = RE_ARCHIVE_LINK.search(cur_html)
                if m_html:
                    rem_html = f"{cur_html[:m_html.start()].strip()} {cur_html[m_html.end():].strip()}".strip()
                    content['caption'] = sanitize_html(rem_html) if rem_html else ""
                else:
                    content['caption'] = sanitize_html(cleaned_corpus_text) if cleaned_corpus_text != f">>{resolved_pnum}" else ""
            try:
                logger.info(f"🔗 ID #{reply_to_post} распознан из архивной ссылки/цитаты в тексте сообщения!")
            except Exception:
                pass

    msg_drop_source = "handle_message:shadow_mute" if is_shadow_muted else ""
    msg_drop_reason = shadow_reason if is_shadow_muted else ""
    if not is_shadow_muted and text_for_corpus and not is_admin(user_id, board_id):
        if is_spam_filtered(text_for_corpus, board_id, user_id, include_links=False):
            is_shadow_muted = True
            msg_drop_source = "handle_message:spam_filter"
            msg_drop_reason = "is_spam_filtered"

    if text_for_corpus and not is_shadow_muted:
        async with storage_lock: last_messages.append(text_for_corpus)
        if board_id != 'trash':
            spawn_task(check_and_send_contextual_reply(message.bot, user_id, text_for_corpus, board_id, stream=stream))
    if not is_admin(user_id, board_id):
        user_settings = await _load_user_settings_from_db_if_missing(b_data, user_id, board_id)
        is_gif_msg = (message.content_type == 'animation') or (
            message.content_type == 'document' and _is_gif_document_message(message)
        )
        if is_gif_msg and user_settings.get('shadow_gif'):
            is_shadow_muted = True
            if not msg_drop_source:
                msg_drop_source, msg_drop_reason = "handle_message:shadow_gif", "Users.shadow_ban_gif=1"
        elif message.content_type == 'sticker' and user_settings.get('shadow_sticker'):
            is_shadow_muted = True
            if not msg_drop_source:
                msg_drop_source, msg_drop_reason = "handle_message:shadow_sticker", "Users.shadow_ban_sticker=1"
        if user_settings.get('shadow_media') and message.content_type != 'text':
            is_shadow_muted = True
            if not msg_drop_source:
                msg_drop_source, msg_drop_reason = "handle_message:shadow_media", "Users.shadow_ban_media=1"
    if is_sage: content['is_sage'] = True

    # --- НАЧАЛО ИЗМЕНЕНИЙ (Логика "Быстрой цитаты") ---
    quote_info_for_post = await build_quick_quote_info(reply_to_post)
    if quote_info_for_post:
        content['quote_info'] = quote_info_for_post
    # --- КОНЕЦ ИЗМЕНЕНИЙ ---

    # Баян. Шэдоу-мут не считаем: пост никто не увидит, и счётчик бы врал.
    if _media_unique_id and not is_shadow_muted:
        from common.database import register_media_repost
        _times = await register_media_repost(board_id, _media_unique_id, file_id=content.get('file_id'))
        if _times > 1:
            content['repost_count'] = _times

    if is_shadow_muted:
        logger.info(f"👻 [MSG DIVERTED: SHADOW_MUTE] user={user_id} board={board_id} reply_to={reply_to_post}")
        shadow_reply_mid = (
            message.reply_to_message.message_id
            if (reply_to_post and message.reply_to_message and isinstance(getattr(message.reply_to_message, 'message_id', None), int))
            else None
        )
        await process_shadow_reject(shared_state.ShadowRejectContext(
            bot=message.bot,
            board_id=board_id,
            user_id=user_id,
            content=content,
            reply_to_post=reply_to_post,
            stream=stream,
            reply_to_message_id=shadow_reply_mid,
            drop_source=msg_drop_source or "handle_message:shadow_mute",
            drop_reason=msg_drop_reason,
        ))
    else:
        post_num = await process_new_post(shared_state.NewPostParams(
            bot_instance=message.bot,
            board_id=board_id,
            user_id=user_id,
            content=content,
            reply_to_post=reply_to_post,
            is_shadow_muted=False,
            stream=stream,
            reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
            chat_type=getattr(message.chat, 'type', 'private') or 'private'
        ))
        if post_num and _media_unique_id:
            from common.database import register_media_repost
            await register_media_repost(
                board_id,
                _media_unique_id,
                post_num=post_num,
                file_id=content.get('file_id'),
                increment=False,
            )
        if not post_num:
            logger.error(
                f"❌ [MSG DROPPED: PROCESS_NEW_POST_RETURNED_NONE] user={user_id} board={board_id} "
                f"reply_to={reply_to_post} text={repr(text_for_corpus or content.get('text') or '')[:80]}"
            )
            try:
                from common.user_action_log import log_user_action_bg
                log_user_action_bg(user_id, "post_fail", board_id=board_id, status="failed", detail="process_new_post returned None")
            except Exception:
                pass
            try:
                await message.answer(
                    "⚠️ Не удалось опубликовать пост (временный сбой). Попробуй ещё раз.",
                    parse_mode="HTML",
                )
            except (TelegramBadRequest, TelegramForbiddenError) as notify_err:
                logger.warning("Failed to notify user=%s about dropped post on /%s/: %s", user_id, board_id, notify_err)
        if post_num and user_id > 0 and not getattr(message.from_user, 'is_bot', False):
            if reply_to_post:
                spawn_task(_maybe_send_hot_argument_battle_nudge(
                    message.bot,
                    board_id,
                    user_id,
                    reply_to_post,
                    post_num,
                ))
            is_music = (message.content_type == 'audio') or (message.content_type == 'document' and is_music_document(message.document))
            voice_roast_fired = False
            if message.content_type in ('voice', 'video_note') and board_id != 'trash':
                v_obj = message.voice if message.content_type == 'voice' else message.video_note
                v_dur = getattr(v_obj, 'duration', 1) if v_obj else 0
                v_sz = getattr(v_obj, 'file_size', 1) if v_obj else 0
                if (v_dur is not None and v_dur <= 0) or (v_sz is not None and v_sz <= 0):
                    logger.info(f"🔇 [Voice/VideoNote] Message {post_num} has empty/0 duration ({v_dur}s, {v_sz}b). Skipping voice roast.")
                else:
                    voice_roast_fired = True
                    spawn_task(transcribe_and_roast_voice_note(message.bot, message, board_id, stream=stream, post_num=post_num))
            elif is_music and board_id != 'trash':
                if MUSIC_ROASTS_ENABLED:
                    spawn_task(handle_music_roast(message.bot, message, board_id, stream=stream, post_num=post_num))

            has_media_desc = bool(
                content.get('image_description')
                or content.get('media_description')
                or content.get('vision_desc')
            )
            if is_music or voice_roast_fired:
                text_for_intervention = ""
            elif message.content_type in ('voice', 'video_note') and not (text_for_corpus or message.caption):
                text_for_intervention = ""
            else:
                raw_interv = text_for_corpus or message.text or message.caption or ""
                # Do NOT roast bare [sticker]/[photo] placeholders unless Vision description exists
                text_for_intervention = raw_interv if (raw_interv or (has_media_desc and reply_to_post)) else ""
            has_msg_media = message.content_type in ('photo', 'video', 'animation', 'sticker', 'document')
            reply_target_is_ai = False
            if reply_to_post:
                _, _, _is_rl_tgt, reply_target_is_ai = await _load_reply_target_meta(reply_to_post)
            direct_cyberchad_candidate = False
            if text_for_intervention and board_id != 'trash':
                # Only treat reply_to_bot as suppressing direct summons when replying to an actual AI post;
                # replies to newspaper/bank/game bot posts must NOT silence direct summons!
                # Use semantic pre_gate_cyberchad_candidate (not legacy narrow regex) so bare "чед"/"кч"/">>123 кто прав?"
                # never trigger schedule_persona_reply concurrently with trigger_cyberchad_with_rate_limit.
                if reply_target_is_ai or (not _is_bare_media_placeholder_text(text_for_intervention)):
                    _pg_ok, _pg_reason, _ = pre_gate_cyberchad_candidate(
                        text_for_intervention,
                        user_id=user_id,
                        board_id=board_id,
                        reply_to_post=reply_to_post,
                        parent_is_ai=reply_target_is_ai,
                        has_media_desc=has_media_desc,
                        recent_fight_active=False,
                        self_post_num=post_num,
                    )
                    direct_cyberchad_candidate = _pg_ok and _pg_reason in (
                        "reply_to_ai", "soft_alias", "reply_call_or_question"
                    )
                spawn_task(trigger_cyberchad_with_rate_limit(
                    message.bot, board_id, user_id, text_for_intervention,
                    post_num=post_num, reply_to_post=reply_to_post, stream=stream,
                    has_media=has_msg_media, has_media_desc=has_media_desc,
                ))
            should_reply = False
            def extract_msg_media_file_id(msg):
                if not msg: return None
                if getattr(msg, 'photo', None): return msg.photo[-1].file_id
                # FileRegistry keys on original_file_id (30/30 live match vs 0/30 for thumb.file_id)
                if getattr(msg, 'video', None): return msg.video.file_id
                if getattr(msg, 'animation', None): return msg.animation.file_id
                if getattr(msg, 'video_note', None): return msg.video_note.file_id
                if getattr(msg, 'sticker', None): return msg.sticker.file_id
                if getattr(msg, 'document', None): return msg.document.file_id
                return None
            photo_id = extract_msg_media_file_id(message) or extract_msg_media_file_id(message.reply_to_message)
            if not reply_target_is_ai and not direct_cyberchad_candidate:
                raw_passive_text = message.text or message.caption or ""
                target_worthy, _ = is_target_worthy_for_spontaneous(raw_passive_text, has_media_desc=has_media_desc)
                if target_worthy and not _is_pure_url_or_promo_spam(raw_passive_text) and can_fire_spontaneous(board_id, user_id)[0]:
                    _p_cnt = await _get_user_board_post_count_fast(user_id, board_id)
                    if _p_cnt is None or _p_cnt >= 3:
                        if _is_persona_favorite(b_data, user_id):
                            now_t_fav = time.time()
                            # Фавориты Чеда: шанс 4.0%, кулдаун 180 секунд (режется общим бюджетом 20m/40m, 3/час)
                            if (now_t_fav - last_persona_board_ts.get(board_id, 0) >= 180.0) and random.random() < 0.04:
                                should_reply = True
                        else:
                            # Глобальный пассивный тригер: шанс 2.5%, кулдаун 240 секунд
                            now_t_glob = time.time()
                            if (now_t_glob - last_persona_board_ts.get(board_id, 0) >= 240.0) and random.random() < 0.025:
                                should_reply = True
            if should_reply:
                last_persona_board_ts[board_id] = time.time()  # race guard
                text_chunk = message.text or message.caption or f"[{message.content_type}]"
                spawn_task(schedule_persona_reply(message.bot, board_id, post_num, text_chunk, stream, is_admin_trigger=False, photo_file_id=photo_id, is_dialogue=False))
            # --- THE ANCHOR (Мудрый Чед) ---
            from anchor_bot import anchor_tick, trigger_anchor_post
            if board_id != 'trash' and anchor_tick(board_id):
                spawn_task(trigger_anchor_post(message.bot, board_id, stream))

async def check_spam(user_id: int, msg: Message, board_id: str) -> bool:
    if is_admin(user_id, board_id):
        return True

    # Fast in-memory drop FIRST (< 0.1ms, zero DB, zero locks)
    if is_user_in_memory_shadow_muted(user_id, board_id):
        logger.info(f"👻 [CHECK_SPAM: IN_MEMORY_SHADOW_MUTED] user={user_id} board={board_id}")
        return True

    content, msg_type = _get_msg_content_and_type(msg)
    raw_content_type = msg.content_type

    from common.spam_filter import (
        evaluate_message_for_autoshadowmute,
        handle_shadow_mute_continuation
    )
    from common.database import is_shadow_muted


    f_id, f_uid = None, None
    file_obj = getattr(msg, raw_content_type, None)
    if isinstance(file_obj, list) and file_obj:
        file_obj = file_obj[-1]
    if file_obj:
        f_id = getattr(file_obj, 'file_id', None)
        f_uid = getattr(file_obj, 'file_unique_id', None)

    # 0. Crash / Exploit Sticker Protection (Dynamic Lottie Guard)
    from common.lottie_guard import is_sticker_safe, KNOWN_CRASH_FILE_IDS
    sticker_obj = (getattr(msg, 'sticker', None) or file_obj) if raw_content_type == 'sticker' else None
    if sticker_obj:
        is_safe, guard_reason = await is_sticker_safe(msg.bot, sticker_obj)
        if not is_safe:
            try:
                main.runtime_logger.warning(
                    f"🚨 [CRASH_STICKER_BLOCKED] Dropped exploit sticker {f_id} (uid={f_uid}) from user {user_id}: {guard_reason}"
                )
            except Exception:
                pass
            try:
                db_st = await get_pool()
                async with db_transaction(db_st):
                    await db_st.execute("UPDATE Users SET shadow_ban_sticker = 1 WHERE user_id = ?", (user_id,))
                b_data = board_data.setdefault(board_id, {})
                _ensure_user_settings_entry(b_data, user_id)['shadow_sticker'] = True
            except Exception:
                pass
            try:
                from common.database import apply_shadow_mute
                await apply_shadow_mute(user_id, board_id, duration_seconds=1200.0, reason=f"Эксплойт-стикер Lottie: {guard_reason}", is_exponential=False)
                await msg.delete()
            except Exception:
                pass
            return "DROP"
    elif f_id in KNOWN_CRASH_FILE_IDS or f_uid in KNOWN_CRASH_FILE_IDS:
        try:
            main.runtime_logger.warning(f"🚨 [CRASH_STICKER_BLOCKED] Dropped crash sticker {f_id} from user {user_id}")
        except Exception:
            pass
        try:
            from common.database import apply_shadow_mute
            await apply_shadow_mute(user_id, board_id, duration_seconds=1200.0, reason="Краш-стикер", is_exponential=False)
            await msg.delete()
        except Exception:
            pass
        return "DROP"

    # 0.5 Known Extreme Content / BannedHashes Pre-check (reuses FileRegistry + file_unique_id + TTL cache; zero TG downloads / VLM calls)
    if (f_id or f_uid) and raw_content_type in ('photo', 'video', 'animation', 'document', 'video_note'):
        try:
            from extreme_defense_engine import lookup_cached_media_verdict, process_file_extreme_defense
            verdict = await lookup_cached_media_verdict(
                file_id=f_id,
                file_unique_id=f_uid,
                board_id=board_id,
            )
            if verdict.get("is_extreme"):
                ext_cat = verdict.get("category") or "REAL_GORE"
                ext_reason = verdict.get("reason") or "cached extreme verdict"
                v_src = verdict.get("source") or "cache"
                logger.warning(
                    f"🚫 [EXTREME_MEDIA_FAST_BLOCK] user={user_id} file={f_id} fuid={f_uid} "
                    f"src={v_src} matched {ext_cat} ({ext_reason})"
                )
                spawn_task(process_file_extreme_defense(
                    bot=msg.bot,
                    file_id=verdict.get("matched_file_id") or f_id or "",
                    tags=verdict.get("tags") or "",
                    description=verdict.get("description") or "",
                    post_num=0,
                    author_id=user_id,
                    board_id=board_id,
                    force_category=ext_cat if verdict.get("is_banned_hash") else None,
                    force_reason=ext_reason if verdict.get("is_banned_hash") else None,
                ))
                return True  # Route to process_shadow_reject!
        except Exception as fr_err:
            logger.debug(f"Extreme media registry pre-check failed: {fr_err}")

    msg_date_ts = msg.date.timestamp() if getattr(msg, 'date', None) else time.time()
    media_group_id = getattr(msg, 'media_group_id', None)

    from common.spam_filter import get_user_total_posts
    posts_count = await get_user_total_posts(user_id)

    # If user is already shadow-muted:
    if await is_shadow_muted(user_id, board_id):
        # Пользователь уже в теневом муте. Сообщение тихо отбрасывается (drop silently)
        # через process_shadow_reject без уведомлений о муте и БЕЗ накрутки штрафного времени!
        # Мут должен истекать в свой назначенный срок, а не становиться вечным.
        logger.info(f"👻 [CHECK_SPAM: ALREADY_SHADOW_MUTED] user={user_id} board={board_id}")
        await handle_shadow_mute_continuation(user_id, board_id, reason="Постинг в муте (тихий дроп без продления)")
        return True  # Let handle_message route to process_shadow_reject!

    # Forward context: forwarded board copies / reposts become the sender's
    # own message textually — duplicate-text detectors must exempt them.
    try:
        _is_forward = bool(is_forward_message(msg) or is_forwarded_from_bot(msg, getattr(msg, 'bot', None)))
    except Exception:
        _is_forward = False

    # 1. Comprehensive auto-shadowmute evaluation (Flood, Link/Ad spam, Cross-board, 3+ Bayans in 3 min)
    # Include media caption and unforwarded hidden text_link entity URLs so hidden spam cannot bypass text detectors.
    msg_caption = getattr(msg, 'caption', None)
    eval_base_text = msg_caption if (msg_caption and raw_content_type != 'text') else (
        content if isinstance(content, str) and content != f_id else None
    )
    if not _is_forward and isinstance(eval_base_text, str):
        raw_entities = getattr(msg, 'caption_entities', None) if (msg_caption and raw_content_type != 'text') else getattr(msg, 'entities', None)
        if isinstance(raw_entities, (list, tuple)):
            extra_urls = [
                ent.url for ent in raw_entities
                if isinstance(getattr(ent, 'url', None), str) and ent.url and ent.url not in eval_base_text
            ]
            if extra_urls:
                eval_base_text = f"{eval_base_text}\n" + " ".join(extra_urls)
    eval_content: Any = (
        {'caption': eval_base_text, 'file_id': f_id, 'file_unique_id': f_uid}
        if (msg_caption and raw_content_type != 'text')
        else (eval_base_text if eval_base_text is not None else content)
    )
    should_mute, mute_reason, mute_exp = await evaluate_message_for_autoshadowmute(
        user_id=user_id,
        board_id=board_id,
        content=eval_content,
        msg_type=msg_type or raw_content_type,
        raw_content_type=raw_content_type,
        file_unique_id=f_uid,
        file_id=f_id,
        now_ts=msg_date_ts,
        is_reply=bool(getattr(msg, 'reply_to_message', None)),
        posts_count=posts_count,
        media_group_id=media_group_id,
        is_forward=_is_forward
    )
    if should_mute:
        if mute_exp == 0.0 or mute_reason == "double_tap_drop" or "Сетевой дубль" in mute_reason:
            logger.info(f"👻 [CHECK_SPAM: DOUBLE_TAP_SILENT_DROP] user={user_id} board={board_id}")
            try:
                await msg.delete()
            except Exception:
                pass
            return "DROP"

        logger.warning(f"🚫 [CHECK_SPAM: SHADOW_MUTE_TRIGGERED] user={user_id} board={board_id} reason='{mute_reason}' exp={mute_exp}")
        from common.database import log_global_event
        spawn_task(log_global_event('bot', f"🚫 AUTO-SPAM: Шедоумут юзера {user_id} на /{board_id}/: {mute_reason}"))
        try:
            from extreme_defense_engine import send_auto_snitch_alert
            rem_sec = max(0, int(round(mute_exp - time.time()))) if mute_exp else 0
            if rem_sec >= 86400:
                dur_label = f"{rem_sec // 86400} дн"
            elif rem_sec >= 3600:
                dur_label = f"{rem_sec // 3600} ч"
            else:
                dur_label = f"{max(1, round(rem_sec / 60))} мин"
            exp_str = (
                f"Автомут: {dur_label} (до {datetime.fromtimestamp(mute_exp, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')})"
                if mute_exp
                else "Автомут активен"
            )
            details_text = msg_caption or (content if isinstance(content, str) and content != f_id else "")
            spawn_task(send_auto_snitch_alert(
                bot=msg.bot,
                user_id=user_id,
                board_id=board_id,
                post_num=None,
                reason=f"Авто-шедоумут спам-фильтра: {mute_reason}",
                details=details_text[:250] if details_text else "(Медиа / файл)",
                extra_info=exp_str
            ))
        except Exception as snitch_err:
            logger.warning(f"Failed to send snitch alert for spam filter: {snitch_err}")
        return True

    # 2. Legacy / rate limit analysis
    legacy_text = msg_caption or (content if isinstance(content, str) else "")
    result, level = await analyze_message_for_spam(user_id, board_id, legacy_text, msg_type, raw_content_type, skip_bayan=True, posts_count=posts_count, is_forward=_is_forward)
    if result == SpamResult.GLOBAL_BAN_REQUIRED:
        msg_str = f"🚨 [GLOBAL] РЕЙД-БОТ / СПАМЕР ОБНАРУЖЕН: user {user_id}. Выдан глобальный теневой мут на 7 дней на ВСЕХ досках."
        logger.warning(f"🚨 [CHECK_SPAM: GLOBAL_BAN_TRIGGERED] user={user_id}")
        print(msg_str)
        from common.database import apply_shadow_mute, log_global_event
        spawn_task(log_global_event('bot', msg_str))
        try:
            from extreme_defense_engine import send_auto_snitch_alert
            spawn_task(send_auto_snitch_alert(
                bot=msg.bot,
                user_id=user_id,
                board_id=board_id,
                post_num=None,
                reason="Глобальный рейд-бот / спамер (теневой мут 7 дней)",
                details=content[:250] if content else "(Медиа / файл)",
                extra_info="Теневой мут применен на ВСЕХ досках (board='ALL')."
            ))
        except Exception:
            pass
        await apply_shadow_mute(user_id, 'ALL', duration_seconds=7 * 86400.0, reason="Глобальный рейд-бот / спамер (веерный спам)", is_exponential=False)
        return True  # Route to process_shadow_reject!
    elif result in (SpamResult.BAYAN_MUTE, SpamResult.SHADOW_MUTE_REQUIRED):
        logger.info(f"👻 [CHECK_SPAM: BAYAN_OR_SHADOW] user={user_id} board={board_id} result={result}")
        from common.database import apply_shadow_mute
        await apply_shadow_mute(user_id, board_id, duration_seconds=1200.0, reason=f"Автошедоумут ({result.name})", is_exponential=False)
        return True  # Route to process_shadow_reject!
    elif result == SpamResult.BAN_REQUIRED:
        logger.warning(f"🚫 [CHECK_SPAM: RATE_LIMIT_BAN] user={user_id} board={board_id} type={msg_type}")
        from common.database import apply_shadow_mute, log_global_event
        await apply_shadow_mute(user_id, board_id, duration_seconds=300.0, reason=f"Рейт-лимит спама {msg_type}", is_exponential=False)
        spawn_task(log_global_event('bot', f"🚫 RATE-LIMIT: Теневой мут 5 мин юзера {user_id} на /{board_id}/ ({msg_type})"))
        try:
            from extreme_defense_engine import send_auto_snitch_alert
            spawn_task(send_auto_snitch_alert(
                bot=msg.bot,
                user_id=user_id,
                board_id=board_id,
                post_num=None,
                reason=f"Превышение рейт-лимита {msg_type} (мут 5 мин)",
                details=content[:250] if content else f"Тип: {msg_type}",
                extra_info="Временный мут на 300 секунд."
            ))
        except Exception:
            pass
        return True  # Route to process_shadow_reject!

    rules = SPAM_RULES.get(msg_type)
    if not rules:
        return True

    from common.spam_filter import _spam_violations
    now = datetime.now(UTC)
    violations = _spam_violations[board_id].setdefault(user_id, {'level': 0, 'last_reset': now})

    b_data = board_data.get(board_id)
    if not b_data:
        return False
    if not _check_repeats(user_id, b_data, (content, msg_type), rules, violations):
        logger.warning(f"🚫 [CHECK_SPAM: REPEAT_SPAM] user={user_id} board={board_id} type={msg_type}")
        from common.database import apply_shadow_mute
        await apply_shadow_mute(user_id, board_id, duration_seconds=300.0, reason=f"Спам повторами {msg_type}", is_exponential=False)
        return True  # Route to process_shadow_reject!

    return True

async def apply_penalty(bot_instance: Bot, user_id: int, msg_type: str, board_id: str, stream: str='ru', reason: str = ""):
    if is_admin(user_id, board_id):
        return
    async with acquire_spam_lock(user_id):
        from common.database import apply_shadow_mute

        if not reason:
            violation_type = {
                'text': 'текстовый спам / флуд', 'sticker': 'спам стикерами', 'animation': 'спам гифками',
                'audio': 'спам аудио', 'photo': 'спам фото', 'video': 'спам видео', 'media': 'спам медиа'
            }.get(msg_type, 'спам / частый постинг')
            reason = f"Автошедоумут за {violation_type}"

        await apply_shadow_mute(user_id, board_id, duration_seconds=1200.0, reason=reason, is_exponential=False)

_shadow_reject_num_lock = LazyLock()
_shadow_thread_local_counters: dict[tuple[str, str, int], int] = {}


async def process_shadow_reject(ctx: shared_state.ShadowRejectContext):
    """
    Эмулирует успешную публикацию поста, но отправляет его ТОЛЬКО автору.
    Не пишет пост в таблицу Posts, резервирует номер в sqlite_sequence
    для исключения коллизий номерков с последующими реальными постами.
    Форматирует заголовок, бейджи и контент строго как при обычной публикации.
    """
    # Искусственный лаг 0.5-1.5с эмулирует реальную обработку и доставку ДО вычисления номера,
    # чтобы минимизировать окно рассинхронизации с параллельными реальными/системными постами
    await asyncio.sleep(random.uniform(0.5, 1.5))

    async with _shadow_reject_num_lock:
        db_max_post = 0
        db = None
        try:
            async with asyncio.timeout(0.5):
                db = await get_pool()
                async with db.execute("SELECT COALESCE(MAX(post_num), 0) FROM Posts") as cur:
                    row = await cur.fetchone()
                    if row and isinstance(row[0], int):
                        db_max_post = row[0]
                try:
                    async with db.execute(
                        "SELECT COALESCE(seq, 0) FROM sqlite_sequence WHERE name = 'Posts'"
                    ) as seq_cur:
                        seq_row = await seq_cur.fetchone()
                        if seq_row and isinstance(seq_row[0], int):
                            db_max_post = max(db_max_post, seq_row[0])
                except Exception:
                    pass
        except Exception:
            db_max_post = 0
            db = None

        shadow_key = (ctx.board_id, ctx.user_id)
        user_shadow_key = ("__user__", ctx.user_id)
        last_fake_post_num = max(
            shadow_fake_post_counters.get(shadow_key, 0),
            shadow_fake_post_counters.get(user_shadow_key, 0),
        )
        current_counter = state.get('post_counter', 0)
        fake_post_num = max(db_max_post, current_counter, last_fake_post_num) + 1
        shadow_fake_post_counters[shadow_key] = fake_post_num
        shadow_fake_post_counters[user_shadow_key] = fake_post_num
        # Продвигаем post_counter в RAM и sqlite_sequence, чтобы последующие реальные посты других юзеров не коллидили по номеру
        state['post_counter'] = fake_post_num

        if db is not None:
            try:
                async with asyncio.timeout(0.5):
                    from common.db_pool import db_transaction
                    async with db_transaction(db, immediate=True):
                        cur = await db.execute(
                            "UPDATE sqlite_sequence SET seq = MAX(COALESCE(seq, 0), ?) WHERE name = 'Posts'",
                            (fake_post_num,)
                        )
                        if getattr(cur, "rowcount", 0) == 0:
                            await db.execute(
                                "INSERT INTO sqlite_sequence (name, seq) VALUES ('Posts', ?)",
                                (fake_post_num,)
                            )
            except Exception as seq_err:
                logger.error(
                    "🚨 [SHADOW_SEQ_ADVANCE_FAILED] board=%s fake_post_num=%s err=%s",
                    ctx.board_id, fake_post_num, seq_err, exc_info=True,
                )

    # Передаем реальный ctx.user_id вместо 0, чтобы сохранились VIP-префиксы, кастомные бейджи и авторский цвет
    b_data = board_data.get(ctx.board_id, {})
    user_loc = b_data.get('user_state', {}).get(ctx.user_id, {}).get('location', 'main')
    if ctx.board_id in THREAD_BOARDS and user_loc and user_loc != 'main':
        thread_info = b_data.get('threads_data', {}).get(user_loc) or get_thread_info(ctx.board_id, str(user_loc)) or {}
        real_local_next = len(thread_info.get('posts', [])) + 1
        t_key = (ctx.board_id, str(user_loc), ctx.user_id)
        local_post_num = max(real_local_next, _shadow_thread_local_counters.get(t_key, 0) + 1)
        _shadow_thread_local_counters[t_key] = local_post_num
        if len(_shadow_thread_local_counters) > 2000:
            for k in list(_shadow_thread_local_counters.keys())[:500]:
                _shadow_thread_local_counters.pop(k, None)
        header_text = await format_thread_post_header(
            ctx.board_id, local_post_num, ctx.user_id, thread_info,
            stream=ctx.stream, global_post_num=fake_post_num
        )
    else:
        header_text = await format_header(ctx.board_id, fake_post_num, ctx.user_id, stream=ctx.stream)

    repost_count = ctx.content.get('repost_count')
    if isinstance(repost_count, int) and repost_count > 1:
        header_text = f"🪗 БАЯН ×{repost_count}\n{header_text}"

    user_content = ctx.content.copy()
    user_content['header'] = header_text
    user_content['post_num'] = fake_post_num
    user_content['is_shadow_reject'] = True
    user_content['reply_to_post'] = ctx.reply_to_post

    # Добавляем превью цитаты, если пост был ответом на другой пост
    if ctx.reply_to_post and 'quote_info' not in user_content:
        quote_info = await build_quick_quote_info(ctx.reply_to_post, current_max_override=fake_post_num - 1)
        if not quote_info:
            try:
                fake_parent = _shadow_fake_posts.get((ctx.user_id, int(ctx.reply_to_post)))
                if fake_parent:
                    quote_distance = getattr(shared_state, 'QUICK_QUOTE_POST_DISTANCE', QUICK_QUOTE_POST_DISTANCE)
                    if quote_distance <= 0 or (fake_post_num - 1 - int(ctx.reply_to_post)) > quote_distance:
                        quote_info = _quote_info_from_content(fake_parent.get('content'))
            except (ValueError, TypeError):
                pass
        if quote_info:
            user_content['quote_info'] = quote_info

    reply_mid = ctx.reply_to_message_id if (ctx.reply_to_post and isinstance(ctx.reply_to_message_id, int)) else None
    if ctx.reply_to_post and reply_mid is None:
        try:
            p_int = int(ctx.reply_to_post)
            reply_mid = _shadow_post_to_mid.get((ctx.user_id, p_int))
            if reply_mid is None:
                raw_copy = post_to_messages.get(p_int, {}).get(ctx.user_id)
                if raw_copy:
                    reply_mid = raw_copy[0] if isinstance(raw_copy, list) else raw_copy
        except (ValueError, TypeError):
            pass

    reply_info_for_author = {ctx.user_id: reply_mid} if (ctx.reply_to_post and reply_mid is not None) else None

    send_results = await send_message_to_users(shared_state.BroadcastConfig(
        bot_instance=ctx.bot,
        board_id=ctx.board_id,
        recipients={ctx.user_id}, # Только автор!
        content=user_content,
        reply_info=reply_info_for_author
    ))
    _record_shadow_fake_post(ctx.user_id, fake_post_num, ctx.board_id, user_content, send_results)
    try:
        from common.shadow_reject_store import record_shadow_reject_log
        spawn_task(record_shadow_reject_log(
            user_id=ctx.user_id,
            board_id=ctx.board_id,
            content=user_content,
            fake_post_num=fake_post_num,
            reply_to_post=ctx.reply_to_post,
            drop_source=getattr(ctx, "drop_source", "") or "shadow_reject",
            drop_reason=getattr(ctx, "drop_reason", "") or "",
        ))
    except Exception:
        pass
    logger.info(f"👻 [SHADOW] Теневой отброс поста #{fake_post_num} от {ctx.user_id} на доске {ctx.board_id}")

async def build_quick_quote_info(reply_to_post: int | None, current_max_override: int | None = None) -> dict | None:
    if not reply_to_post:
        return None
    try:
        reply_to_post_num = int(reply_to_post)
    except (ValueError, TypeError):
        return None
    if reply_to_post_num <= 0:
        return None

    try:
        current_max_post = await get_max_post_num()
        current_max = int(current_max_post or 0)
    except Exception:
        current_max = 0
    if current_max_override is not None:
        current_max = max(current_max, int(current_max_override))

    quote_distance = getattr(shared_state, 'QUICK_QUOTE_POST_DISTANCE', QUICK_QUOTE_POST_DISTANCE)
    if quote_distance > 0 and (current_max - reply_to_post_num) <= quote_distance:
        return None
    try:
        replied_post_data = await get_post_by_num(reply_to_post_num)
    except Exception:
        return None
    if not replied_post_data:
        return None
    return _quote_info_from_content(replied_post_data.get('content'))

async def ensure_user_in_valid_thread(bot: Bot, board_id: str, user_id: int) -> bool:
    """
    Проверяет, находится ли пользователь в существующем треде.
    Если тред не существует (удалён), переводит пользователя на main и отправляет уведомление.
    Возвращает True, если перевод был выполнен (user был в невалидном треде).
    """
    b_data = board_data.get(board_id)
    if not b_data:
        return False
    user_s = b_data['user_state'].setdefault(user_id, {})
    location = user_s.get('location', 'main')
    if location != 'main':
        thread_info = get_thread_info(board_id, location)
        if not thread_info:
            user_s['location'] = 'main'
            notify_text = ("Тред, в котором вы находились, был удалён. Вы возвращены на главную доску."
                           if board_id != 'int' else
                           "Thread you were in has been deleted. You have been returned to the main board.")
            try:
                await bot.send_message(user_id, notify_text)
            except TelegramForbiddenError:
                try:
                    if hasattr(main, 'purge_users_from_board_ram'):
                        await main.purge_users_from_board_ram(board_id, [user_id])
                except Exception:
                    pass
            except TelegramBadRequest as e:
                logger.warning("TelegramBadRequest in ensure_user_in_valid_thread for user %s: %s", user_id, e)
            except TelegramRetryAfter as e:
                await asyncio.sleep(float(getattr(e, "retry_after", 5) or 5) + 1.0)
            except Exception as e:
                logger.exception("Failed to notify user %s of thread deletion: %s", user_id, e)
            return True
    return False

def _parse_and_split_multi_replies(text: str) -> tuple[list[tuple[int, str]], bool]:
    """
    Парсит текст на предмет мультиответов (>>post_num) и разбивает его на блоки.
    - Игнорирует случаи, когда в тексте меньше двух ссылок >>post_num.
    - Ограничивает количество ответов до 3. 4-й и последующие блоки
      присоединяются к тексту 3-го блока.
    - Сохраняет префиксный текст перед первым ответом в первый блок.
    - При стаканье цитат (например, >>1 >>2 текст) распространяет текст на пустые блоки.
    :param text: Исходный текст сообщения.
    :return: Кортеж, где:
             - Первый элемент: список кортежей (post_num, text_chunk).
               Пустой список, если это не мультиответ.
             - Второй элемент: bool флаг, True если сработал лимит в 3 ответа.
    """
    if not text:
        return [], False
    matches = list(itertools.islice(RE_MULTI_REPLY_LOCAL.finditer(text), 4))
    limit_hit = False
    if len(matches) < 2:
        return [], False
    blocks = []
    prefix = text[:matches[0].start()].strip()
    for i, current_match in enumerate(matches):
        try:
            post_num = int(current_match.group(1))
        except (ValueError, IndexError):
            continue # Пропускаем некорректный паттерн
        text_start = current_match.end()
        is_last_match = (i == len(matches) - 1)
        text_end = len(text) if is_last_match else matches[i + 1].start()
        text_chunk = text[text_start:text_end].strip()
        if i == 0 and prefix:
            text_chunk = f"{prefix} {text_chunk}".strip() if text_chunk else prefix
        blocks.append((post_num, text_chunk))
    if len(blocks) > 3:
        limit_hit = True
        third_block_content_start_pos = matches[2].end()
        merged_text_content = text[third_block_content_start_pos:].strip()
        merged_third_block = (blocks[2][0], merged_text_content)
        blocks = blocks[:2] + [merged_third_block]

    # Inherit text backwards for stacked quotes (e.g. ">>1 >>2 >>3 text")
    for idx in range(len(blocks) - 2, -1, -1):
        if not blocks[idx][1] and blocks[idx + 1][1]:
            blocks[idx] = (blocks[idx][0], blocks[idx + 1][1])

    return blocks, limit_hit

async def _send_notification_quietly(bot: Bot, chat_id: int, text: str) -> None:
    """
    Необязательное уведомление «в никуда»: юзер мог заблокировать бота.

    Нужна отдельной корутиной, чтобы такую отправку можно было запускать через
    spawn_task из-под db_lock, не удерживая его на время сетевого вызова.
    """
    try:
        await bot.send_message(chat_id, text, parse_mode="HTML", disable_notification=True)
    except TelegramForbiddenError:
        pass
    except TelegramBadRequest as e:
        logger.warning("TelegramBadRequest in _send_notification_quietly for %s: %s", chat_id, e)
    except TelegramRetryAfter as e:
        await asyncio.sleep(float(getattr(e, "retry_after", 5) or 5) + 1.0)
    except Exception as e:
        logger.exception("_send_notification_quietly failed for %s: %s", chat_id, e)

def _spawn_media_group_shadow_log(
    user_id: int,
    board_id: str,
    message: Message,
    drop_source: str,
    drop_reason: str = "",
) -> None:
    try:
        from common.shadow_reject_store import record_shadow_reject_log
        payload = _build_shadow_echo_content(message)
        if getattr(message, "media_group_id", None):
            payload["media_group_id"] = str(message.media_group_id)
        spawn_task(record_shadow_reject_log(
            user_id=user_id,
            board_id=board_id,
            content=payload,
            drop_source=drop_source,
            drop_reason=drop_reason,
        ))
    except Exception:
        pass


@message_router.message(F.media_group_id)
async def handle_media_group_init(message: Message, board_id: str | None, stream: str = 'ru'):
    """
    (ИСПРАВЛЕННАЯ ВЕРСИЯ)
    Собирает сообщения медиагруппы и НЕМЕДЛЕННО удаляет оригинал для консистентного UX.
    """
    media_group_id = message.media_group_id
    from_user = getattr(message, "from_user", None)
    if not from_user:
        return
    user_id = from_user.id
    if not board_id or not media_group_id:
        return
    logger.info("📩 [MSG RECEIVED] user=%s chat=%s board=%s type=media_group mg=%s", user_id, getattr(getattr(message, "chat", None), "id", 0), board_id, media_group_id)
    try:
        from common.user_action_log import log_user_action_bg
        log_user_action_bg(user_id, "media_upload", board_id=board_id, status="ok", target_ref=f"mg:{media_group_id}")
    except Exception:
        pass
    media_group_key = _media_group_state_key(message.chat.id, media_group_id)
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        pass  # Race condition or API error: message already handled or deleted

    if media_group_key in sent_media_groups:
        return
    b_data = board_data.get(board_id)
    if not b_data:
        logger.warning("🚫 [MG DROPPED: NO_BOARD] user=%s board=%s mg=%s", user_id, board_id, media_group_id)
        return None
    if not is_admin(user_id, board_id):
        # Shadow mute — silent drop (resilient to DB lock/timeouts)
        if is_user_in_memory_shadow_muted(user_id, board_id):
            _spawn_media_group_shadow_log(user_id, board_id, message, "media_group:shadow_mute", "shadow_mute (RAM)")
            return
        try:
            from common.database import get_shadow_mute_info as _sm_info_mg
            _mg_info = await _sm_info_mg(user_id, board_id)
            if _mg_info.get('is_muted'):
                _mg_exp = _mg_info.get('expires_at') or (time.time() + float(_mg_info.get('remaining_seconds') or 1200.0))
                set_in_memory_shadow_mute(user_id, board_id, _mg_exp)
                _spawn_media_group_shadow_log(
                    user_id, board_id, message, "media_group:shadow_mute", str(_mg_info.get("reason") or "Mutes.shadow")
                )
                return
        except Exception as _sm_err:
            logger.warning("handle_media_group_init get_shadow_mute_info failed for user=%s board=%s: %s", user_id, board_id, _sm_err)
            b_sm = b_data.get('shadow_mutes', {})
            if user_id in b_sm and b_sm[user_id] > datetime.now(UTC):
                _spawn_media_group_shadow_log(user_id, board_id, message, "media_group:shadow_mute", "board_data.shadow_mutes")
                return
        mutes = b_data.get('mutes', {})
        if user_id in b_data.get('users', {}).get('banned', set()):
            logger.warning("🚫 [MG DROPPED: BANNED] user=%s board=%s mg=%s", user_id, board_id, media_group_id)
            _spawn_media_group_shadow_log(user_id, board_id, message, "media_group:banned", "users.banned")
            return
        if mutes.get(user_id) and mutes[user_id] > datetime.now(UTC):
            logger.warning("🚫 [MG DROPPED: MUTE_ACTIVE] user=%s board=%s mg=%s", user_id, board_id, media_group_id)
            try:
                from common.user_action_log import log_user_action_bg
                log_user_action_bg(user_id, "mute_block", board_id=board_id, status="blocked", target_ref=f"mg:{media_group_id}")
            except Exception:
                pass
            return
    b_data.setdefault('last_activity', {})[user_id] = datetime.now(UTC)
    active_users_set = b_data.setdefault('users', {}).setdefault('active', set())
    if user_id not in active_users_set:
        active_users_set.add(user_id)
        try:
            await add_or_activate_user(user_id, board_id)
        except Exception as _act_err:
            logger.debug("add_or_activate_user failed in handle_media_group_init: %s", _act_err)

    is_leader = False
    effective_mg_key = media_group_key
    inherited_reply_to_post = None
    inherited_reply_to_mid = None
    async with media_group_creation_lock:
        orig_group = current_media_groups.get(media_group_key)
        if orig_group and orig_group.get('status') == 'processing':
            inherited_reply_to_post = orig_group.get('reply_to_post')
            inherited_reply_to_mid = orig_group.get('reply_to_message_id')
        effective_mg_key = _pick_active_media_group_key(media_group_key)
        if effective_mg_key not in current_media_groups:
            is_leader = True
            current_media_groups[effective_mg_key] = {
                'is_initializing': True,
                'init_event': asyncio.Event(),
                'media_group_id': media_group_id,
                'media_group_key': effective_mg_key,
                'chat_id': message.chat.id,
            }

    group = current_media_groups.get(effective_mg_key)
    if not group:
        return

    if is_leader:
        try:
            # Проверка на репост-спам из публичных каналов (освобождена доска /sex/)
            if board_id != "sex" and not is_admin(user_id, board_id):
                from common.spam_filter import is_repost_from_public, check_repost_spam_async
                if is_repost_from_public(message, message.bot):
                    is_repost_blocked, toxic_reply, mute_exp = await check_repost_spam_async(
                        user_id, message, board_id=board_id, auto_apply_mute=True,
                        media_group_id=media_group_id, bot_instance=message.bot
                    )
                    if is_repost_blocked:
                        logger.warning(f"👻 [MEDIA_GROUP_REPOST_SPAM_SHADOW_BLOCKED] user={user_id} board={board_id}: {toxic_reply}")
                        _spawn_media_group_shadow_log(
                            user_id, board_id, message, "media_group:repost_spam", str(toxic_reply or "repost_spam")
                        )
                        try:
                            await message.delete()
                        except Exception:
                            pass
                        current_media_groups.pop(effective_mg_key, None)
                        _mt = media_group_timers.pop(effective_mg_key, None)
                        if _mt and not _mt.done():
                            _mt.cancel()
                        if 'init_event' in group:
                            group['init_event'].set()
                        return

            # Проверяем только flood для медиагруппы — НЕ используем fake 'text' тип,
            # чтобы медиагруппы не засчитывались в rate-limit текстовых сообщений.
            # Это устраняло ложные автомуты при активной дискуссии + медиагруппах.
            if not is_admin(user_id, board_id):
                from common.spam_filter import check_flood, get_user_total_posts, get_user_tier
                msg_date_ts = message.date.timestamp() if getattr(message, 'date', None) else time.time()
                mg_posts_count = await get_user_total_posts(user_id)
                # Flood-only check для медиагруппы с учетом ветеранских лимитов и медиа-бонусов
                is_flood, flood_reason = check_flood(
                    user_id, board_id, now_ts=msg_date_ts,
                    is_reply=bool(message.reply_to_message),
                    posts_count=mg_posts_count, is_media=True,
                    media_group_id=media_group_id
                )
                if is_flood:
                    _spawn_media_group_shadow_log(
                        user_id, board_id, message, "media_group:flood", f"Флуд медиагруппами: {flood_reason}"
                    )
                    from common.database import apply_shadow_mute, log_global_event
                    tier = get_user_tier(mg_posts_count)
                    base_sec = tier.get('flood_base_mute_sec', 300.0)
                    mg_exp = await apply_shadow_mute(user_id, board_id, duration_seconds=base_sec,
                                                     reason=f"Флуд медиагруппами: {flood_reason}", is_exponential=False)
                    spawn_task(log_global_event('bot', f"🚫 AUTO-SPAM (MEDIAGRP): Шедоумут юзера {user_id} на /{board_id}/: {flood_reason}"))
                    try:
                        from extreme_defense_engine import send_auto_snitch_alert
                        exp_str = f"Автомут: {max(1, round(base_sec / 60))} мин (до {datetime.fromtimestamp(mg_exp, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')})" if mg_exp else ""
                        spawn_task(send_auto_snitch_alert(
                            bot=message.bot,
                            user_id=user_id,
                            board_id=board_id,
                            post_num=None,
                            reason=f"Авто-шедоумут спам-фильтра (альбом): {flood_reason}",
                            details=(message.caption or "(Медиагруппа)")[:250],
                            extra_info=exp_str,
                        ))
                    except Exception:
                        pass
                    current_media_groups.pop(effective_mg_key, None)
                    if 'init_event' in group:
                        group['init_event'].set()
                    return

            reply_to_post = inherited_reply_to_post
            reply_to_mid = inherited_reply_to_mid
            if message.reply_to_message:
                own_reply = await resolve_reply_from_message(message.reply_to_message, message.chat.id)
                if own_reply:
                    reply_to_post = own_reply
                    reply_to_mid = message.reply_to_message.message_id
            raw_caption_html = _extract_caption_html(message)
            safe_caption_html = sanitize_html(raw_caption_html)
            is_fwd_group = is_forwarded_from_bot(message, message.bot) or is_forward_message(message)
            if safe_caption_html and (is_fwd_group or contains_board_post_header(safe_caption_html)):
                safe_caption_html = format_forwarded_quote(safe_caption_html, is_forward=is_fwd_group)
            if not reply_to_post and raw_caption_html:
                resolved_pnum, cleaned_cap = await resolve_archive_or_inline_reply(raw_caption_html)
                if resolved_pnum:
                    reply_to_post = resolved_pnum
                    safe_caption_html = sanitize_html(cleaned_cap)
                    if is_fwd_group or contains_board_post_header(safe_caption_html):
                        safe_caption_html = format_forwarded_quote(safe_caption_html, is_forward=is_fwd_group)
                    try:
                        logger.info(f"🔗 ID #{reply_to_post} распознан из архивной ссылки в подписи медиагруппы!")
                    except Exception:
                        pass
            group.update({
                'board_id': board_id, 'author_id': user_id, 'stream': stream,
                'timestamp': datetime.now(UTC), 'raw_messages':[], 'caption': safe_caption_html,
                'is_forward': bool(is_fwd_group),
                'reply_to_post': reply_to_post, 'processed_messages': set(),
                'source_message_ids': set(),
                'reply_to_message_id': reply_to_mid
            })
            group.pop('is_initializing', None)
        except Exception as _mg_init_exc:
            # Если инициализация упала — очищаем группу, иначе она зависнет навсегда
            # с тяжёлыми raw_messages в RAM (media_group_key может содержать сотни МБ при пике).
            current_media_groups.pop(effective_mg_key, None)
            _mt = media_group_timers.pop(effective_mg_key, None)
            if _mt and not _mt.done():
                _mt.cancel()
            logger.warning(f"⚠️ [media_group] Ошибка инициализации лидера {effective_mg_key}: {_mg_init_exc!r}")
            raise
        finally:
            if 'init_event' in group:
                group['init_event'].set()
    else:
        if 'init_event' in group:
            try:
                await asyncio.wait_for(group['init_event'].wait(), timeout=15.0)
            except asyncio.TimeoutError:
                logger.warning(
                    "⚠️ Таймаут ожидания инициализации (15s) для media_group %s (board=%s, user=%s, msg_id=%s); элемент пропущен",
                    effective_mg_key, board_id, user_id, message.message_id,
                )
                return
        group = current_media_groups.get(effective_mg_key)
        if not group or group.get('is_initializing'):
            logger.warning(
                "⚠️ media_group %s недоступна после ожидания инициализации (board=%s, user=%s, msg_id=%s); элемент пропущен",
                effective_mg_key, board_id, user_id, message.message_id,
            )
            return
        if group.get('status') != 'processing':
            # Если ответ/подпись пришли на втором или последующем элементе альбома (out-of-order / 2nd photo caption)
            if group.get('reply_to_post') is None and message.reply_to_message:
                late_reply = await resolve_reply_from_message(message.reply_to_message, message.chat.id)
                if late_reply:
                    group['reply_to_post'] = late_reply
                    group['reply_to_message_id'] = message.reply_to_message.message_id
            raw_late_html = _extract_caption_html(message)
            if not group.get('caption') and raw_late_html:
                late_safe_html = sanitize_html(raw_late_html)
                is_fwd_late = is_forwarded_from_bot(message, message.bot) or is_forward_message(message)
                if late_safe_html and (is_fwd_late or contains_board_post_header(late_safe_html)):
                    late_safe_html = format_forwarded_quote(late_safe_html, is_forward=is_fwd_late)
                if group.get('reply_to_post') is None:
                    resolved_late_pnum, cleaned_late_cap = await resolve_archive_or_inline_reply(late_safe_html)
                    if resolved_late_pnum:
                        group['reply_to_post'] = resolved_late_pnum
                        late_safe_html = "" if cleaned_late_cap == f">>{resolved_late_pnum}" else sanitize_html(cleaned_late_cap)
                group['caption'] = late_safe_html
                group['is_forward'] = bool(group.get('is_forward') or is_fwd_late)

    if group.get('status') == 'processing':
        # Never append to a group already being processed (item would be silently lost on pop).
        raw_late_html = _extract_caption_html(message)
        late_safe_html = sanitize_html(raw_late_html) if raw_late_html else ""
        is_fwd_late = is_forwarded_from_bot(message, message.bot) or is_forward_message(message)
        if late_safe_html and (is_fwd_late or contains_board_post_header(late_safe_html)):
            late_safe_html = format_forwarded_quote(late_safe_html, is_forward=is_fwd_late)
        late_reply_to_post = group.get('reply_to_post')
        late_reply_to_mid = group.get('reply_to_message_id')
        if late_reply_to_post is None and message.reply_to_message:
            late_reply_to_post = await resolve_reply_from_message(message.reply_to_message, message.chat.id)
            if late_reply_to_post:
                late_reply_to_mid = message.reply_to_message.message_id
        if late_reply_to_post is None and raw_late_html:
            resolved_late_pnum, cleaned_late_cap = await resolve_archive_or_inline_reply(raw_late_html)
            if resolved_late_pnum:
                late_reply_to_post = resolved_late_pnum
                late_safe_html = "" if cleaned_late_cap == f">>{resolved_late_pnum}" else sanitize_html(cleaned_late_cap)
        async with media_group_creation_lock:
            overflow_key = _pick_active_media_group_key(media_group_key)
            if overflow_key not in current_media_groups:
                current_media_groups[overflow_key] = {
                    'board_id': board_id, 'author_id': user_id, 'stream': stream,
                    'timestamp': datetime.now(UTC), 'raw_messages': [], 'caption': late_safe_html,
                    'is_forward': bool(is_fwd_late),
                    'reply_to_post': late_reply_to_post, 'processed_messages': set(),
                    'source_message_ids': set(),
                    'reply_to_message_id': late_reply_to_mid,
                    'media_group_id': media_group_id,
                    'media_group_key': overflow_key,
                    'chat_id': message.chat.id,
                }
            effective_mg_key = overflow_key
            group = current_media_groups[overflow_key]

    group.get('source_message_ids', set()).add(message.message_id)
    if group.get('extreme_blocked'):
        return

    # Known Extreme Content / BannedHashes cached pre-check for album items (zero TG downloads / VLM calls)
    if not is_admin(user_id, board_id):
        mg_c_type = str(getattr(message.content_type, 'value', message.content_type)).lower()
        if mg_c_type in ('photo', 'video', 'animation', 'document', 'video_note'):
            mg_obj = getattr(message, mg_c_type, None)
            if isinstance(mg_obj, list) and mg_obj:
                mg_obj = mg_obj[-1]
            mg_fid = getattr(mg_obj, 'file_id', None) if mg_obj else None
            mg_fuid = getattr(mg_obj, 'file_unique_id', None) if mg_obj else None
            if mg_fid or mg_fuid:
                try:
                    from extreme_defense_engine import lookup_cached_media_verdict, process_file_extreme_defense
                    mg_verdict = await lookup_cached_media_verdict(
                        file_id=mg_fid,
                        file_unique_id=mg_fuid,
                        board_id=board_id,
                    )
                    if mg_verdict.get("is_extreme"):
                        mg_cat = mg_verdict.get("category") or "REAL_GORE"
                        mg_reason = mg_verdict.get("reason") or "cached extreme verdict"
                        logger.warning(
                            "🚫 [MG_EXTREME_MEDIA_FAST_BLOCK] user=%s board=%s file=%s fuid=%s src=%s cat=%s",
                            user_id, board_id, mg_fid, mg_fuid, mg_verdict.get("source"), mg_cat,
                        )
                        group['extreme_blocked'] = True
                        sent_media_groups.append(media_group_key)
                        async with media_group_creation_lock:
                            current_media_groups.pop(effective_mg_key, None)
                            _mt_ext = media_group_timers.pop(effective_mg_key, None)
                            if _mt_ext and not _mt_ext.done():
                                _mt_ext.cancel()
                        _spawn_media_group_shadow_log(
                            user_id, board_id, message, "media_group:extreme_precheck", f"{mg_cat}: {mg_reason}"
                        )
                        spawn_task(process_file_extreme_defense(
                            bot=message.bot,
                            file_id=mg_verdict.get("matched_file_id") or mg_fid or "",
                            tags=mg_verdict.get("tags") or "",
                            description=mg_verdict.get("description") or "",
                            post_num=0,
                            author_id=user_id,
                            board_id=board_id,
                            force_category=mg_cat if mg_verdict.get("is_banned_hash") else None,
                            force_reason=mg_reason if mg_verdict.get("is_banned_hash") else None,
                        ))
                        return
                except Exception as mg_ext_err:
                    logger.debug(f"Media group extreme pre-check failed: {mg_ext_err}")

    if message.message_id not in group.get('processed_messages', set()):
        group.get('raw_messages',[]).append(message)
        group.get('processed_messages', set()).add(message.message_id)

    async with media_group_creation_lock:
        if effective_mg_key in media_group_timers:
            media_group_timers[effective_mg_key].cancel()
        media_group_timers[effective_mg_key] = spawn_task(
            complete_media_group_after_delay(effective_mg_key, message.bot, delay=1.5)
        )
