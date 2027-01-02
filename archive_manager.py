import shared_state
import asyncio
import os
import sys
import mimetypes
import re
import random
import logging
import time
import ipaddress
import socket
from urllib.parse import urljoin, urlparse
from datetime import datetime, timezone
import aiohttp
from aiogram import Bot
from aiogram.types import LinkPreviewOptions
from aiogram.exceptions import TelegramRetryAfter, TelegramNetworkError, TelegramBadRequest, TelegramForbiddenError
import io
from typing import *

from shared_state import *
from common.config import (
    DATA_DIR,
    ADMIN_IDS,
    STORAGE_CHANNELS,
    ARCHIVE_TARGET_STANDBY_COUNT,
    DEAD_ARCHIVE_CHANNEL_IDS,
)
from common.board_config import BOARD_CONFIG
from common.html_utils import escape_html, convert_site_tags_to_telegram
from common.text_utils import sanitize_html, clean_html_tags, generate_poll_text_display, clean_html_for_tg
from common.database import (
    add_channel_copy,
    delete_channel_copies_by_posts,
    get_active_archive_channels,
    get_active_public_archive_channel,
    get_all_channel_copies_bulk,
    list_archive_channels,
    log_global_event,
    promote_standby_archive_channel,
    record_archive_channel_failure,
    record_archive_channel_success,
    seed_archive_channels_from_config,
    upsert_archive_channel,
)

logger = logging.getLogger(__name__)

_INACCESSIBLE_CHANNELS: set[int] = set()
_BOT_INACCESSIBLE_CHANNELS: set[tuple[Any, int]] = set()
_LAST_CHANNEL_ERRORS: dict[int, str] = {}

_DEFAULT_MIRROR_CHANNELS_SNAPSHOT: list[int] = [int(c) for c in (MIRROR_CHANNELS or []) if c]
_LAST_SYNCED_MIRROR_CHANNELS: list[int] | None = None
_DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT: int = int(ARCHIVE_CHANNEL_ID or 0)
_LAST_SYNCED_ARCHIVE_CHANNEL_ID: int | None = None
_LAST_MISSING_ARCHIVE_WARN_TS: float = 0.0
_LAST_MISSING_ARCHIVE_WARN_STATE: tuple[int, tuple[tuple[int, str], ...]] | None = None
_MISSING_ARCHIVE_WARN_COOLDOWN_SEC: float = 6 * 3600.0


def _resolve_fallback_news_channel_id(banned_ids: set[int] | None = None) -> int:
    """Returns active NEWS_CHANNEL_ID or BEST_CHANNEL_ID fallback distinct from banned/dead channels."""
    def _parse_cid(raw: Any) -> int:
        if raw is None:
            return 0
        s = str(raw).strip()
        if not s:
            return 0
        stripped = s.removeprefix("-")
        if not (stripped.isascii() and stripped.isdigit()):
            return 0
        return int(s)

    def _is_valid(cid: int) -> bool:
        if not cid or cid in _INACCESSIBLE_CHANNELS or cid in DEAD_ARCHIVE_CHANNEL_IDS:
            return False
        if banned_ids and cid in banned_ids:
            return False
        return True

    candidates: list[int] = []
    # 1. Explicit NEWS_CHANNEL_ID env or shared_state attribute
    env_news = _parse_cid(os.getenv("NEWS_CHANNEL_ID", ""))
    if env_news:
        candidates.append(env_news)
    ss_news = _parse_cid(getattr(shared_state, "NEWS_CHANNEL_ID", 0))
    if ss_news:
        candidates.append(ss_news)

    # 2. BEST_CHANNEL_ID env or shared_state attribute (live default: -1002827087363)
    env_best = _parse_cid(os.getenv("BEST_CHANNEL_ID", ""))
    if env_best:
        candidates.append(env_best)
    ss_best = _parse_cid(getattr(shared_state, "BEST_CHANNEL_ID", 0))
    if ss_best:
        candidates.append(ss_best)

    # 3. Centralized news_channel_publisher fallback (guarded against circular imports)
    try:
        from news_channel_publisher import get_target_channels
        pub_primary, _ = get_target_channels()
        pub_cid = _parse_cid(pub_primary)
        if pub_cid:
            candidates.append(pub_cid)
    except Exception:
        pass

    for cid in candidates:
        if _is_valid(cid):
            return cid
    return 0


def _mark_bot_channel_inaccessible(bot: Any, channel_id: int, err: Exception | str) -> None:
    bot_key = _get_bot_key(bot)
    _BOT_INACCESSIBLE_CHANNELS.add((bot_key, int(channel_id)))
    _LAST_CHANNEL_ERRORS[int(channel_id)] = str(err)[:500]


def _collect_archive_candidate_bots(
    bots: dict[str, Any] | None = None,
    board_id: str | None = None,
    primary_bot: Any = None,
    prefer_archive_bot: bool = False,
) -> list[Any]:
    """Builds a deduplicated ordered list of candidate bots for archive operations."""
    g_bots = getattr(shared_state, 'GLOBAL_BOTS', {}) or {}
    archive_bot_id = getattr(shared_state, 'ARCHIVE_POSTING_BOT_ID', ARCHIVE_POSTING_BOT_ID)
    candidate_bots: list[Any] = []

    def _add(b: Any) -> None:
        if b is not None and b not in candidate_bots:
            candidate_bots.append(b)

    if primary_bot is not None and (not board_id or board_id in AUTHORIZED_ARCHIVE_BOTS):
        _add(primary_bot)
    for pool in (bots, g_bots):
        if not isinstance(pool, dict) or not pool:
            continue
        if prefer_archive_bot:
            _add(pool.get(archive_bot_id))
            _add(pool.get('b'))
            if board_id:
                _add(pool.get(board_id))
        else:
            if board_id and board_id in AUTHORIZED_ARCHIVE_BOTS:
                _add(pool.get(board_id))
            _add(pool.get(archive_bot_id))
            _add(pool.get('b'))
        for b in pool.values():
            _add(b)
    _add(primary_bot)
    return candidate_bots


async def sync_runtime_archive_targets(db=None) -> dict[str, Any]:
    """
    Synchronizes runtime archive constants (ARCHIVE_CHANNEL_ID, MIRROR_CHANNELS,
    STORAGE_CHANNELS['ru'], REALTIME_ARCHIVE_CHANNEL_ID) with active ArchiveChannels rows.
    """
    global ARCHIVE_CHANNEL_ID, MIRROR_CHANNELS
    global _LAST_SYNCED_ARCHIVE_CHANNEL_ID, _LAST_SYNCED_MIRROR_CHANNELS

    active_rows = await get_active_archive_channels(db=db)
    banned_rows = await list_archive_channels(status="banned", db=db)

    active_ids = {int(r["channel_id"]) for r in active_rows}
    for cid in active_ids:
        _INACCESSIBLE_CHANNELS.discard(cid)
    for b_row in banned_rows:
        _INACCESSIBLE_CHANNELS.add(int(b_row["channel_id"]))

    public_row = next((r for r in active_rows if r["role"] == "public_open"), None)
    storage_row = next((r for r in active_rows if r["role"] == "private_storage"), None)
    standby_rows = [r for r in active_rows if r["role"] == "standby_private"]

    pub_id = int(public_row["channel_id"]) if public_row else 0
    stor_id = int(storage_row["channel_id"]) if storage_row else 0
    mirror_ids = [int(r["channel_id"]) for r in active_rows]

    ARCHIVE_CHANNEL_ID = pub_id
    MIRROR_CHANNELS = list(mirror_ids)
    _LAST_SYNCED_ARCHIVE_CHANNEL_ID = pub_id
    _LAST_SYNCED_MIRROR_CHANNELS = list(mirror_ids)

    shared_state.ARCHIVE_CHANNEL_ID = pub_id
    if isinstance(getattr(shared_state, "MIRROR_CHANNELS", None), list):
        shared_state.MIRROR_CHANNELS[:] = mirror_ids
    else:
        shared_state.MIRROR_CHANNELS = list(mirror_ids)

    if stor_id and isinstance(STORAGE_CHANNELS, dict):
        STORAGE_CHANNELS["ru"] = stor_id

    main_mod = sys.modules.get("main")
    if main_mod is not None:
        if hasattr(main_mod, "REALTIME_ARCHIVE_CHANNEL_ID"):
            main_mod.REALTIME_ARCHIVE_CHANNEL_ID = pub_id
        if hasattr(main_mod, "ARCHIVE_CHANNEL_ID"):
            main_mod.ARCHIVE_CHANNEL_ID = pub_id
        if hasattr(main_mod, "MIRROR_CHANNELS"):
            main_mod.MIRROR_CHANNELS = list(mirror_ids)

    pp_mod = sys.modules.get("post_processor")
    if pp_mod is not None and hasattr(pp_mod, "ARCHIVE_CHANNEL_ID"):
        pp_mod.ARCHIVE_CHANNEL_ID = pub_id

    return {
        "public_open": pub_id,
        "private_storage": stor_id,
        "standby_private": [int(r["channel_id"]) for r in standby_rows],
        "mirror_channels": mirror_ids,
        "banned_channels": [int(r["channel_id"]) for r in banned_rows],
    }


async def _resolve_mirror_channels_for_delivery() -> list[int]:
    """
    Resolves active mirror channels for post delivery.
    Preserves explicit test monkey-patches on archive_manager.MIRROR_CHANNELS while
    enforcing DB ArchiveChannels active/banned status and suppressing known dead channels.
    """
    cur_mirror = [int(c) for c in (MIRROR_CHANNELS or []) if int(c or 0) != 0]
    externally_patched = (
        cur_mirror != _DEFAULT_MIRROR_CHANNELS_SNAPSHOT
        and (_LAST_SYNCED_MIRROR_CHANNELS is None or cur_mirror != _LAST_SYNCED_MIRROR_CHANNELS)
    )

    banned_rows = await list_archive_channels(status="banned")
    banned_ids = {int(r["channel_id"]) for r in banned_rows}
    for bid in banned_ids:
        _INACCESSIBLE_CHANNELS.add(bid)

    if externally_patched:
        return [
            cid for cid in cur_mirror
            if cid not in _INACCESSIBLE_CHANNELS and cid not in banned_ids
        ]

    all_db_rows = await list_archive_channels()
    if all_db_rows:
        return [
            int(r["channel_id"])
            for r in all_db_rows
            if r["status"] == "active" and int(r["channel_id"]) not in _INACCESSIBLE_CHANNELS
        ]

    # Legacy fallback when ArchiveChannels has not been seeded yet: suppress known dead defaults.
    return [
        cid for cid in cur_mirror
        if cid not in _INACCESSIBLE_CHANNELS
        and cid not in banned_ids
        and cid not in DEAD_ARCHIVE_CHANNEL_IDS
    ]


async def _resolve_public_archive_channel_id() -> int:
    """
    Resolves the single open public archive channel (public_open).
    Preserves explicit test monkey-patches on archive_manager.ARCHIVE_CHANNEL_ID.
    """
    cur_pub = int(ARCHIVE_CHANNEL_ID or 0)
    externally_patched = (
        cur_pub != _DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT
        and (_LAST_SYNCED_ARCHIVE_CHANNEL_ID is None or cur_pub != _LAST_SYNCED_ARCHIVE_CHANNEL_ID)
    )
    if externally_patched:
        return 0 if cur_pub in _INACCESSIBLE_CHANNELS else cur_pub

    pub_row = await get_active_public_archive_channel()
    if pub_row:
        cid = int(pub_row["channel_id"])
        return 0 if cid in _INACCESSIBLE_CHANNELS else cid

    all_db_rows = await list_archive_channels()
    if all_db_rows:
        global _LAST_MISSING_ARCHIVE_WARN_TS, _LAST_MISSING_ARCHIVE_WARN_STATE
        now_t = time.monotonic()
        state_key = (
            len(all_db_rows),
            tuple(sorted((int(r["channel_id"]), str(r["status"])) for r in all_db_rows)),
        )
        if (
            _LAST_MISSING_ARCHIVE_WARN_TS == 0.0
            or state_key != _LAST_MISSING_ARCHIVE_WARN_STATE
            or (now_t - _LAST_MISSING_ARCHIVE_WARN_TS >= _MISSING_ARCHIVE_WARN_COOLDOWN_SEC)
        ):
            _LAST_MISSING_ARCHIVE_WARN_TS = now_t
            _LAST_MISSING_ARCHIVE_WARN_STATE = state_key
            logger.warning(
                "No active public_open archive channel in ArchiveChannels (total=%d; all banned/disabled/inaccessible).",
                len(all_db_rows),
            )
        return 0

    if cur_pub and cur_pub not in _INACCESSIBLE_CHANNELS and cur_pub not in DEAD_ARCHIVE_CHANNEL_IDS:
        return cur_pub
    return 0


async def notify_admins_archive_failover(
    event: dict[str, Any],
    bots: dict[str, Any] | None = None,
) -> int:
    """Sends a clear alert to ADMIN_IDS on channel ban or standby failover promotion."""
    failover = event.get("failover") or {}
    promoted = bool(failover.get("promoted"))
    dead_cid = event.get("channel_id")
    role = event.get("role", "unknown")
    err_txt = escape_html(str(event.get("error") or "all bots inaccessible")[:200])

    if promoted:
        old_pub = failover.get("old_public_channel_id") or dead_cid
        new_pub = failover.get("new_public_channel_id")
        rem_standby = int(failover.get("remaining_standby_count", 0))
        target_standby = int(failover.get("target_standby_count", ARCHIVE_TARGET_STANDBY_COUNT))
        vacant = int(failover.get("vacant_standby_slots", max(0, target_standby - rem_standby)))
        text = (
            "🚨 <b>АВТО-ФЕЙЛОВЕР АРХИВА</b>\n\n"
            f"☠️ Открытый канал <code>{old_pub}</code> признан мёртвым/забаненным (<code>{err_txt}</code>) "
            "и переведён в статус <b>banned</b> (повторные попытки остановлены).\n"
            f"✅ Резервный канал <code>{new_pub}</code> автоматически выведен в <b>public_open</b>!\n"
            f"🛡 Осталось закрытых резервных (<code>standby_private</code>): "
            f"<b>{rem_standby}/{target_standby}</b> (свободных слотов: {vacant}).\n\n"
            "📌 <b>Что сделать сейчас:</b>\n"
            "1. Откройте новый канал <code>" + str(new_pub) + "</code> для анонов (при необходимости).\n"
            "2. Создайте новый закрытый резервный канал, добавьте туда ботов и привяжите его командой:\n"
            "<code>/archive add &lt;channel_id&gt; standby_private</code>\n"
            "3. Проверить состояние кластера: <code>/archive status</code>"
        )
        log_msg = (
            f"🚨 ARCHIVE FAILOVER: dead public={old_pub} -> promoted={new_pub}, "
            f"remaining_standby={rem_standby}/{target_standby}"
        )
    elif event.get("banned") and not event.get("already_banned"):
        rem_standby = int(event.get("remaining_standby_count", 0))
        target_standby = int(event.get("target_standby_count", ARCHIVE_TARGET_STANDBY_COUNT))
        role_note = (
            "⚠️ Критично: свободных standby-каналов не осталось!"
            if role == "public_open"
            else "ℹ️ Закрытый канал выключен из рассылки, шумные ретраи остановлены."
        )
        text = (
            "⚠️ <b>АРХИВНЫЙ КАНАЛ ОТКЛЮЧЁН (BANNED)</b>\n\n"
            f"☠️ Канал <code>{dead_cid}</code> (роль: <code>{escape_html(str(role))}</code>) недоступен "
            f"для всех ботов (<code>{err_txt}</code>).\n"
            f"{role_note}\n"
            f"🛡 Активных <code>standby_private</code>: <b>{rem_standby}/{target_standby}</b>.\n\n"
            f"📌 Добавьте замену командой:\n<code>/archive add &lt;channel_id&gt; {escape_html(str(role))}</code>"
        )
        log_msg = (
            f"⚠️ ARCHIVE CHANNEL BANNED: channel={dead_cid} role={role} "
            f"remaining_standby={rem_standby}/{target_standby}"
        )
    else:
        return 0

    try:
        await log_global_event("bot", log_msg)
    except Exception:
        pass

    admin_ids = sorted({int(aid) for aid in (ADMIN_IDS or set()) if int(aid or 0) > 0})
    if not admin_ids:
        return 0

    candidate_bots = _collect_archive_candidate_bots(bots=bots)
    if not candidate_bots:
        return 0

    notified = 0
    for admin_id in admin_ids:
        for bot_inst in candidate_bots:
            try:
                await bot_inst.send_message(admin_id, text, parse_mode="HTML")
                notified += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(float(e.retry_after) + 0.5, 5.0))
            except Exception:
                continue
    return notified


async def handle_archive_channel_all_bots_failed(
    channel_id: int,
    error_text: str = "",
    *,
    bots: dict[str, Any] | None = None,
    all_bots_inaccessible: bool = True,
) -> dict[str, Any]:
    """
    Handles repeated or total bot inaccessibility for a channel:
    marks it banned in SQLite, promotes healthiest standby_private if it was public_open,
    refreshes runtime globals + SystemSettings, and notifies ADMIN_IDS.
    """
    res = await record_archive_channel_failure(
        int(channel_id),
        error_text=error_text or _LAST_CHANNEL_ERRORS.get(int(channel_id), "all bots inaccessible"),
        all_bots_inaccessible=all_bots_inaccessible,
    )
    if res.get("banned"):
        _INACCESSIBLE_CHANNELS.add(int(channel_id))
        await sync_runtime_archive_targets()
        if not res.get("already_banned"):
            await notify_admins_archive_failover(res, bots=bots)
    return res


async def setup_archive_tier_and_sync(
    *,
    public_open: int = 0,
    private_storage: int = 0,
    standby_private: list[int] | None = None,
) -> dict[str, Any]:
    """Convenience helper to seed/configure the 4-tier cluster and synchronize runtime state."""
    if public_open:
        await upsert_archive_channel(public_open, "public_open", priority=10, demote_existing_single_role=True)
    if private_storage:
        await upsert_archive_channel(private_storage, "private_storage", priority=20, demote_existing_single_role=True)
    for idx, sb_id in enumerate(standby_private or []):
        if sb_id:
            await upsert_archive_channel(sb_id, "standby_private", priority=30 + idx * 10)
    await seed_archive_channels_from_config()
    return await sync_runtime_archive_targets()


async def add_archive_channel_and_sync(
    channel_id: int,
    role: str,
    *,
    title: str = "",
    invite_or_username: str = "",
    demote_existing_single_role: bool = True,
) -> dict[str, Any]:
    row = await upsert_archive_channel(
        channel_id,
        role,
        status="active",
        title=title,
        invite_or_username=invite_or_username,
        demote_existing_single_role=demote_existing_single_role,
    )
    _INACCESSIBLE_CHANNELS.discard(int(channel_id))
    for k in list(_BOT_INACCESSIBLE_CHANNELS):
        if k[1] == int(channel_id):
            _BOT_INACCESSIBLE_CHANNELS.discard(k)
    snapshot = await sync_runtime_archive_targets()
    return {"channel": row, "snapshot": snapshot}


async def promote_archive_channel_and_sync(
    target_channel_id: int | None = None,
    *,
    dead_public_channel_id: int | None = None,
    reason: str = "Manual admin promotion",
    bots: dict[str, Any] | None = None,
    notify_admins: bool = False,
) -> dict[str, Any]:
    res = await promote_standby_archive_channel(
        target_channel_id=target_channel_id,
        dead_public_channel_id=dead_public_channel_id,
        reason=reason,
    )
    if dead_public_channel_id:
        _INACCESSIBLE_CHANNELS.add(int(dead_public_channel_id))
    snapshot = await sync_runtime_archive_targets()
    res["runtime"] = snapshot
    if notify_admins and res.get("promoted"):
        await notify_admins_archive_failover(
            {"channel_id": res.get("old_public_channel_id"), "role": "public_open", "error": reason, "failover": res},
            bots=bots,
        )
    return res


async def get_archive_cluster_status() -> dict[str, Any]:
    channels = await list_archive_channels()
    active = [c for c in channels if c["status"] == "active"]
    banned = [c for c in channels if c["status"] == "banned"]
    standby_active = [c for c in active if c["role"] == "standby_private"]
    return {
        "public_open": next((c for c in active if c["role"] == "public_open"), None),
        "private_storage": next((c for c in active if c["role"] == "private_storage"), None),
        "standby_private": standby_active,
        "banned": banned,
        "all_channels": channels,
        "remaining_standby_count": len(standby_active),
        "target_standby_count": ARCHIVE_TARGET_STANDBY_COUNT,
        "vacant_standby_slots": max(0, ARCHIVE_TARGET_STANDBY_COUNT - len(standby_active)),
    }


async def delete_posts_from_all_channels(
    post_nums: list[int],
    bots: dict[str, Any] | None = None,
    *,
    delete_db_copies: bool = True,
    fallback_bot: Any = None,
) -> dict[str, Any]:
    """
    Unified 1-call deletion across ALL linked archive, storage, public, and standby channels
    via ChannelCopies (and Posts.channel_message_id fallback).
    """
    clean_nums = sorted({int(p) for p in post_nums if p is not None})
    if not clean_nums:
        return {"total_copies": 0, "deleted": 0, "already_gone": 0, "failed": 0, "channels": []}

    copies = await get_all_channel_copies_bulk(clean_nums, include_post_channel_message_id=True)
    candidate_bots = _collect_archive_candidate_bots(bots=bots, primary_bot=fallback_bot)

    deleted = 0
    already_gone = 0
    failed = 0
    touched_channels: set[int] = set()

    for _pnum, chan_id, msg_id in copies:
        touched_channels.add(int(chan_id))
        if not candidate_bots:
            failed += 1
            continue

        msg_handled = False
        for bot_inst in candidate_bots:
            bot_key = _get_bot_key(bot_inst)
            if (bot_key, int(chan_id)) in _BOT_INACCESSIBLE_CHANNELS:
                continue
            for attempt in range(2):
                try:
                    await bot_inst.delete_message(chat_id=int(chan_id), message_id=int(msg_id))
                    deleted += 1
                    msg_handled = True
                    break
                except TelegramRetryAfter as e:
                    if attempt == 0:
                        await asyncio.sleep(min(float(e.retry_after) + 0.2, 5.0))
                        continue
                    break
                except TelegramBadRequest as e:
                    err_l = str(e).lower()
                    if (
                        "message to delete not found" in err_l
                        or "message_id_invalid" in err_l
                        or "message can't be deleted" in err_l
                    ):
                        already_gone += 1
                        msg_handled = True
                        break
                    if _is_chat_not_found_or_forbidden(e):
                        _mark_bot_channel_inaccessible(bot_inst, chan_id, e)
                    break
                except TelegramForbiddenError as e:
                    _mark_bot_channel_inaccessible(bot_inst, chan_id, e)
                    break
                except Exception as e:
                    if _is_chat_not_found_or_forbidden(e):
                        _mark_bot_channel_inaccessible(bot_inst, chan_id, e)
                    break
            if msg_handled:
                break
        if not msg_handled:
            failed += 1

    if delete_db_copies:
        await delete_channel_copies_by_posts(clean_nums)

    return {
        "total_copies": len(copies),
        "deleted": deleted,
        "already_gone": already_gone,
        "failed": failed,
        "channels": sorted(touched_channels),
    }


async def delete_post_from_all_channels(
    post_num: int,
    bots: dict[str, Any] | None = None,
    *,
    delete_db_copies: bool = True,
    fallback_bot: Any = None,
) -> dict[str, Any]:
    """Unified 1-call deletion for a single post across all linked archive/mirror/standby channels."""
    return await delete_posts_from_all_channels(
        [int(post_num)],
        bots=bots,
        delete_db_copies=delete_db_copies,
        fallback_bot=fallback_bot,
    )


def _get_bot_key(bot: Any) -> Any:
    if bot is None:
        return 0
    return getattr(bot, 'id', None) or getattr(bot, 'token', None) or id(bot)


def _is_chat_not_found_or_forbidden(e: Exception) -> bool:
    if isinstance(e, TelegramForbiddenError):
        return True
    err_str = str(e).lower()
    return (
        "chat not found" in err_str
        or "channel not found" in err_str
        or "chat_id is empty" in err_str
        or "chat is not accessible" in err_str
        or "chat_not_found" in err_str
        or "bot was blocked" in err_str
        or "bot was kicked" in err_str
        or "bot is not a member" in err_str
        or "not a member of the channel" in err_str
        or "not enough rights to send text messages" in err_str
        or "not enough rights" in err_str
        or "rights to send" in err_str
        or "have no rights to send" in err_str
        or "forbidden" in err_str
        or "peer_id_invalid" in err_str
    )


def _build_archive_header(board_id: str, post_num: int, content: dict, lang: str) -> str:
    raw_header = content.get('header', f"Пост №{post_num}")
    header_text = ""
    match = re.search(r'(.*?)(Пост №\d+.*|Post No\.\d+.*|レス番 \d+.*)', raw_header, re.DOTALL | re.IGNORECASE)

    if match:
        prefix = match.group(1).strip()
        post_part = match.group(2).strip()

        has_letters = bool(re.search(r'[a-zA-Zа-яА-ЯёЁ]', prefix))
        reply_to_num = content.get('reply_to_post')
        reply_suffix = ""
        if reply_to_num:
            reply_suffix = f" (reply to №{reply_to_num})" if lang == 'en' else f" (ответ на №{reply_to_num})"

        if prefix and has_letters:
            if prefix.endswith('-'):
                prefix = prefix[:-1].strip()
            header_text = f"<b>/{board_id}/</b> | {post_part}{reply_suffix}\n\n<b>{prefix} :</b>"
        else:
            prefix_with_space = f"{prefix} " if prefix else ""
            header_text = f"{prefix_with_space}<b>/{board_id}/</b> | {post_part}{reply_suffix}"
    else:
        reply_to_num = content.get('reply_to_post')
        reply_suffix = ""
        if reply_to_num:
            reply_suffix = f" (reply to №{reply_to_num})" if lang == 'en' else f" (ответ на №{reply_to_num})"
        header_text = f"<b>/{board_id}/</b> | {raw_header}{reply_suffix}"
    return header_text


def prepare_telegram_text(text: str, max_len: int = 4096) -> str:
    """
    Безопасно форматирует и обрезает текст для отправки в Telegram:
    - Применяет clean_html_for_tg
    - Если длина превышает max_len, безопасно усекает с запасом под '...' и закрывающие теги
    - Повторно балансирует и закрывает все HTML-теги через clean_html_for_tg
    - Если даже после этого текст превышает max_len, возвращает чистый текст без тегов
    """
    if not text:
        return ""
    cleaned = clean_html_for_tg(text)
    if len(cleaned) <= max_len:
        return cleaned

    cutoff = max(10, max_len - 30)
    truncated = cleaned[:cutoff].rstrip() + "..."
    balanced = clean_html_for_tg(truncated)

    if len(balanced) <= max_len:
        return balanced

    # Фолбэк: голый текст без HTML-тегов, строго обрезанный
    plain = clean_html_tags(text)
    if len(plain) > max_len:
        plain = plain[:max_len - 3] + "..."
    return plain

from aiogram.types import BufferedInputFile, URLInputFile
from common.database import get_file_mirrors, get_file_owner_id, add_file_mirror

_ARCHIVE_DISALLOWED_HOSTNAMES = frozenset({
    "localhost",
    "metadata.google.internal",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
    "169.254.169.254",
    "169.254.170.2",
    "127.0.0.1",
    "::1",
    "[::1]",
})
_ARCHIVE_ALLOWED_HTTP_PORTS = frozenset({80, 443, 8080, 8443})
_ARCHIVE_MAX_REDIRECTS = 5
_ARCHIVE_MAX_HTTP_BYTES = 50 * 1024 * 1024


def _is_safe_ip_addr(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Reject loopback, private, link-local, multicast, unspecified, reserved, and mapped IPs."""
    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
    ):
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        return _is_safe_ip_addr(mapped)
    return True


async def _is_safe_http_url(url: str) -> bool:
    """Validate an external HTTP(S) URL for SSRF protection without blocking the event loop."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        if (parsed.scheme or "").lower() not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if not hostname or hostname in _ARCHIVE_DISALLOWED_HOSTNAMES:
            return False
        if parsed.port is not None and parsed.port not in _ARCHIVE_ALLOWED_HTTP_PORTS:
            return False

        if hostname.isascii() and hostname.isdecimal():
            ip_int = int(hostname)
            return ip_int <= 0xFFFFFFFF and _is_safe_ip_addr(ipaddress.ip_address(ip_int))
        if hostname.startswith("0x"):
            ip_hex = int(hostname, 16)
            return ip_hex <= 0xFFFFFFFF and _is_safe_ip_addr(ipaddress.ip_address(ip_hex))

        try:
            return _is_safe_ip_addr(ipaddress.ip_address(hostname))
        except ValueError:
            addr_info = await asyncio.to_thread(socket.getaddrinfo, hostname, None)
            if not addr_info:
                return False
            for item in addr_info:
                if not _is_safe_ip_addr(ipaddress.ip_address(item[4][0])):
                    return False
            return True
    except Exception:
        return False


def _extract_media_filename(resp: Any, url: str) -> str:
    """Infer a safe filename extension from Content-Type or URL path."""
    fn = "media.dat"
    ct = resp.headers.get("content-type", "")
    if ct:
        guessed = mimetypes.guess_extension(ct.split(";")[0].strip())
        if guessed:
            if guessed == ".jpe":
                guessed = ".jpg"
            fn = f"media{guessed}"
    if fn == "media.dat":
        url_path = str(url).split("?")[0]
        url_ext = os.path.splitext(url_path)[1].lower()
        if url_ext and len(url_ext) <= 5:
            fn = f"media{url_ext}"
    return fn


async def _safe_http_download_media(url: str) -> tuple[bytes | None, str]:
    """Download external media bytes with SSRF validation on the initial URL and every redirect hop."""
    current_url = str(url).strip()
    if not await _is_safe_http_url(current_url):
        logger.warning(f"Blocked unsafe archive media URL: {current_url[:120]}")
        return None, ""

    import httpx
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        for _ in range(_ARCHIVE_MAX_REDIRECTS + 1):
            resp = await client.get(current_url)
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location") or resp.headers.get("Location")
                if not location:
                    return None, ""
                next_url = urljoin(current_url, location)
                if not await _is_safe_http_url(next_url):
                    logger.warning(f"Blocked unsafe archive redirect URL: {next_url[:120]}")
                    return None, ""
                current_url = next_url
                continue
            if resp.status_code == 200 and resp.content and len(resp.content) <= _ARCHIVE_MAX_HTTP_BYTES:
                return resp.content, _extract_media_filename(resp, current_url)
            return None, ""
    return None, ""


async def _download_media_bytes(file_id: str) -> tuple[bytes | None, str]:
    """Downloads file bytes via HTTP URL, file mirrors, or any active bot in GLOBAL_BOTS."""
    if not file_id:
        return None, ""

    # If file_id is already an HTTP URL, download directly
    if str(file_id).startswith(("http://", "https://")):
        try:
            data, fn = await _safe_http_download_media(str(file_id))
            if data:
                return data, fn
        except Exception as http_err:
            logger.debug(f"HTTP download failed for {file_id}: {http_err}")

    # Check FileMirrors for external URL mirrors
    try:
        mirrors = await get_file_mirrors(file_id)
        if mirrors:
            for m_type in ['catbox', 'pixhost', 'huggingface', '0x0', 'imgbb']:
                m_url = mirrors.get(m_type)
                if m_url and isinstance(m_url, str) and m_url.startswith(("http://", "https://")):
                    try:
                        data, fn = await _safe_http_download_media(m_url)
                        if data:
                            return data, fn
                    except Exception:
                        continue
    except Exception:
        pass

    owner_bot = None
    try:
        owner_id = await get_file_owner_id(file_id)
        if owner_id and isinstance(shared_state.GLOBAL_BOTS, dict):
            for b in shared_state.GLOBAL_BOTS.values():
                if getattr(b, 'id', None) == owner_id:
                    owner_bot = b
                    break
    except Exception:
        pass

    candidate_bots = []
    if owner_bot:
        candidate_bots.append(owner_bot)
    if isinstance(shared_state.GLOBAL_BOTS, dict):
        for b in shared_state.GLOBAL_BOTS.values():
            if b not in candidate_bots:
                candidate_bots.append(b)

    for bot_inst in candidate_bots[:10]:
        try:
            buf = io.BytesIO()
            await asyncio.wait_for(bot_inst.download(file_id, destination=buf), timeout=12.0)
            buf.seek(0)
            data = buf.read()
            if data:
                return data, "media.dat"
        except (asyncio.TimeoutError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError):
            continue
        except Exception:
            continue
    return None, ""

async def _resolve_media_source(sender_bot: Bot, orig_fid: str, media_item: dict = None):
    """
    Resolves the best media input for sender_bot:
    1. Returns tg_shadow file_id if present in FileMirrors.
    2. Returns URLInputFile if catbox/pixhost/HTTP URL mirror exists.
    3. Downloads file via owner bot and returns BufferedInputFile.
    4. Defaults to orig_fid string.
    """
    if not orig_fid:
        if media_item and isinstance(media_item, dict):
            if media_item.get('voice_bytes'):
                return BufferedInputFile(media_item['voice_bytes'], filename="cyberchad_roast.ogg")
            if media_item.get('image_bytes'):
                fname = (
                    media_item.get('filename')
                    or media_item.get('banner_filename')
                    or ("document.png" if media_item.get('type') == 'document' else "image.jpg")
                )
                return BufferedInputFile(media_item['image_bytes'], filename=fname)
        return None

    try:
        mirrors = await get_file_mirrors(orig_fid)
        if mirrors:
            if 'tg_shadow' in mirrors and mirrors['tg_shadow']:
                return mirrors['tg_shadow']
            for m_type in ['catbox', 'pixhost', 'huggingface', '0x0', 'imgbb']:
                if m_type in mirrors and mirrors[m_type]:
                    return URLInputFile(mirrors[m_type])
            for m_type, url in mirrors.items():
                if isinstance(url, str) and (url.startswith('http://') or url.startswith('https://')):
                    return URLInputFile(url)
    except Exception as e:
        logger.warning(f"Failed to query file mirrors for {orig_fid}: {e}")

    if media_item:
        for url_key in ['original_url', 'url', 'catbox_url', 'pixhost_url', 'link']:
            u = media_item.get(url_key)
            if u and isinstance(u, str) and u.startswith('http'):
                return URLInputFile(u)

    sender_id = getattr(sender_bot, 'id', None)
    owner_id = await get_file_owner_id(orig_fid)
    if owner_id and sender_id and owner_id != sender_id:
        file_bytes, _ = await _download_media_bytes(orig_fid)
        if file_bytes:
            m_type = (media_item.get('type') if media_item else '') or ''
            ext = 'jpg' if 'photo' in m_type else ('mp4' if 'video' in m_type or 'anim' in m_type else ('png' if 'document' in m_type else 'dat'))
            fallback_name = (media_item.get('filename') if media_item else None) or f"media.{ext}"
            return BufferedInputFile(file_bytes, filename=fallback_name)

    return orig_fid

async def _send_archive_media_group(sender_bot, channel_id: int, content: dict, header_text: str):
    from aiogram.utils.media_group import MediaGroupBuilder
    media_list = content.get('media', [])
    if not media_list:
        return None, []

    raw_cap = content.get('caption', '')
    converted_cap = convert_site_tags_to_telegram(raw_cap)
    full_caption = prepare_telegram_text(f"{header_text}\n\n{sanitize_html(converted_cap)}".strip(), max_len=1024)

    async def _build_group(force_download=False):
        builder = MediaGroupBuilder()
        for i, media_item in enumerate(media_list):
            orig_fid = media_item.get('file_id') or media_item.get('media') or media_item.get('path') or media_item.get('tg_file_id')
            if not orig_fid:
                continue
            m_type = str(media_item.get('type') or '').split('.')[-1].lower()
            caption = full_caption if i == 0 else None

            if force_download:
                file_bytes, downloaded_fn = await _download_media_bytes(orig_fid)
                if file_bytes:
                    ext = None
                    src_name = media_item.get('filename') or media_item.get('path') or ''
                    if src_name:
                        _, f_ext = os.path.splitext(src_name)
                        if f_ext:
                            ext = f_ext.lstrip('.').lower()
                    if not ext and downloaded_fn and downloaded_fn != "media.dat":
                        _, f_ext = os.path.splitext(downloaded_fn)
                        if f_ext:
                            ext = f_ext.lstrip('.').lower()
                    if not ext and media_item.get('mime_type'):
                        guessed = mimetypes.guess_extension(media_item['mime_type'])
                        if guessed:
                            ext = guessed.lstrip('.').lower()
                            if ext == 'jpe':
                                ext = 'jpg'
                    if not ext:
                        ext = 'jpg' if 'photo' in m_type else ('mp4' if any(k in m_type for k in ('video', 'anim')) else ('mp3' if 'audio' in m_type else 'dat'))

                    if media_item.get('filename'):
                        fn = media_item['filename']
                        if not os.path.splitext(fn)[1]:
                            fn = f"{fn}.{ext}"
                    else:
                        fn = f"media_{i}.{ext}"
                    media_src = BufferedInputFile(file_bytes, filename=fn)
                else:
                    logger.warning(f"⚠️ [Archive] Не удалось загрузить байты для {orig_fid}, пропуск элемента #{i}")
                    continue
            else:
                media_src = await _resolve_media_source(sender_bot, orig_fid, media_item)

            if not media_src:
                continue

            if m_type == 'photo': builder.add_photo(media=media_src, caption=caption, parse_mode="HTML")
            elif m_type == 'video': builder.add_video(media=media_src, caption=caption, parse_mode="HTML")
            elif m_type == 'document': builder.add_document(media=media_src, caption=caption, parse_mode="HTML")
            elif m_type == 'audio': builder.add_audio(media=media_src, caption=caption, parse_mode="HTML")
        built = builder.build()
        return built if built else None

    async def _send_text_fallback():
        safe_msg = prepare_telegram_text(f"{header_text}\n\n{sanitize_html(converted_cap)}".strip(), max_len=4096)
        try:
            return await sender_bot.send_message(
                channel_id,
                safe_msg,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                request_timeout=30
            )
        except TelegramBadRequest as tbe:
            logger.warning(f"Media group text fallback HTML error ({tbe}), trying plain text...")
            plain_txt = clean_html_tags(f"{header_text}\n\n{converted_cap}")[:4090]
            try:
                return await sender_bot.send_message(
                    channel_id,
                    plain_txt,
                    parse_mode=None,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                    request_timeout=30
                )
            except Exception:
                return None
        except Exception:
            return None

    try:
        group = await _build_group(force_download=False)
        if not group:
            msg = await _send_text_fallback()
            return msg, []
        sent_msgs = await sender_bot.send_media_group(channel_id, media=group, request_timeout=60)
    except TelegramBadRequest as e:
        if _is_chat_not_found_or_forbidden(e):
            bot_key = _get_bot_key(sender_bot)
            _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
            logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} on media group ({e}).")
            return None, []
        logger.warning(f"⚠️ TelegramBadRequest on media group ({e}). Forcing download fallback...")
        try:
            group = await _build_group(force_download=True)
            if not group:
                logger.warning("⚠️ [Archive] Media group empty after download fallback. Sending text fallback...")
                msg = await _send_text_fallback()
                return msg, []
            sent_msgs = await sender_bot.send_media_group(channel_id, media=group, request_timeout=60)
        except TelegramRetryAfter:
            raise
        except Exception as ex:
            if _is_chat_not_found_or_forbidden(ex):
                bot_key = _get_bot_key(sender_bot)
                _mark_bot_channel_inaccessible(sender_bot, channel_id, ex)
                logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} on media group fallback ({ex}).")
                return None, []
            logger.error(f"❌ Media group fallback failed: {ex}. Sending as text...")
            msg = await _send_text_fallback()
            return msg, []
    except TelegramForbiddenError as e:
        bot_key = _get_bot_key(sender_bot)
        _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
        logger.warning(f"⚠️ [Archive] Bot {bot_key} forbidden on media group for channel {channel_id} ({e}).")
        return None, []
    except TelegramRetryAfter:
        raise
    except (TelegramNetworkError, asyncio.TimeoutError) as net_err:
        logger.warning(f"⚠️ Archive media group timeout to channel {channel_id}: {net_err}. Sending text fallback...")
        msg = await _send_text_fallback()
        return msg, []
    except Exception as e:
        if _is_chat_not_found_or_forbidden(e):
            bot_key = _get_bot_key(sender_bot)
            _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
            logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} ({e}).")
            return None, []
        logger.error(f"⚠️ Failed to send archive media group to channel {channel_id}: {e}")
        msg = await _send_text_fallback()
        return msg, []

    sent_message = None
    new_files_data = []
    if sent_msgs:
        sent_message = sent_msgs[0]
        for idx, sm in enumerate(sent_msgs):
            fid = None
            if sm.photo: fid = sm.photo[-1].file_id
            elif sm.video: fid = sm.video.file_id
            elif sm.document: fid = sm.document.file_id
            elif sm.audio: fid = sm.audio.file_id
            if fid:
                norm_type = str(sm.content_type).split('.')[-1].lower() if sm.content_type else 'photo'
                new_files_data.append({'type': norm_type, 'file_id': fid})
                orig_fid = media_list[idx].get('file_id') or media_list[idx].get('media')
                if orig_fid: await add_file_mirror(orig_fid, 'tg_shadow', fid)
    return sent_message, new_files_data

async def _send_archive_single_media(sender_bot, channel_id: int, content: dict, content_type: str, header_text: str):
    orig_fid = content.get('file_id')
    if not orig_fid and content.get('files'):
        files = content.get('files')
        if isinstance(files, list) and files:
            first_f = files[0]
            if isinstance(first_f, dict):
                orig_fid = first_f.get('file_id') or first_f.get('tg_file_id') or first_f.get('path') or first_f.get('file_path')
            elif isinstance(first_f, str):
                orig_fid = first_f
    if not orig_fid and content.get('media'):
        media = content.get('media')
        if isinstance(media, list) and media:
            first_m = media[0]
            if isinstance(first_m, dict):
                orig_fid = first_m.get('file_id') or first_m.get('tg_file_id')
            elif isinstance(first_m, str):
                orig_fid = first_m
    if not orig_fid and not content.get('voice_bytes') and not content.get('image_bytes'):
        return None, []
    raw_cap = content.get('caption', '')
    converted_cap = convert_site_tags_to_telegram(raw_cap)
    raw_full_cap = f"{header_text}\n\n{sanitize_html(converted_cap)}".strip()
    caption = prepare_telegram_text(raw_full_cap, max_len=1024)
    ct_str = str(content_type).split('.')[-1].lower()
    common_args = {"chat_id": channel_id, "caption": caption, "parse_mode": "HTML", "request_timeout": 60}

    media_source = await _resolve_media_source(sender_bot, orig_fid, content)
    if not media_source:
        if content.get('voice_bytes'):
            media_source = BufferedInputFile(content['voice_bytes'], filename="cyberchad_roast.ogg")
        elif content.get('image_bytes'):
            fname = (
                content.get('filename')
                or content.get('banner_filename')
                or ("collage.png" if ct_str == "document" else "image.jpg")
            )
            media_source = BufferedInputFile(content['image_bytes'], filename=fname)
    if not media_source:
        return None, []

    async def _do_send(src):
        if ct_str == 'photo': return await sender_bot.send_photo(photo=src, **common_args)
        elif ct_str == 'video': return await sender_bot.send_video(video=src, **common_args)
        elif ct_str == 'animation': return await sender_bot.send_animation(animation=src, **common_args)
        elif ct_str == 'document': return await sender_bot.send_document(document=src, **common_args)
        elif ct_str == 'audio': return await sender_bot.send_audio(audio=src, **common_args)
        elif ct_str == 'voice': return await sender_bot.send_voice(voice=src, **common_args)
        elif ct_str == 'sticker':
            await sender_bot.send_sticker(channel_id, sticker=src, request_timeout=60)
            return await sender_bot.send_message(channel_id, prepare_telegram_text(header_text, max_len=4096), parse_mode="HTML", request_timeout=30)
        elif ct_str == 'video_note':
            await sender_bot.send_video_note(channel_id, video_note=src, request_timeout=60)
            return await sender_bot.send_message(channel_id, prepare_telegram_text(header_text, max_len=4096), parse_mode="HTML", request_timeout=30)
        return None

    async def _send_single_text_fallback():
        safe_msg = prepare_telegram_text(raw_full_cap if raw_full_cap else caption, max_len=4096)
        try:
            return await sender_bot.send_message(channel_id, safe_msg, parse_mode="HTML", request_timeout=30)
        except TelegramBadRequest as tbe:
            logger.warning(f"Single media text fallback HTML error ({tbe}), trying plain text...")
            plain_txt = clean_html_tags(raw_full_cap if raw_full_cap else caption)[:4090]
            try:
                return await sender_bot.send_message(channel_id, plain_txt, parse_mode=None, request_timeout=30)
            except Exception:
                return None
        except Exception:
            return None

    sent_message = None
    try:
        sent_message = await _do_send(media_source)
    except TelegramBadRequest as e:
        if _is_chat_not_found_or_forbidden(e):
            bot_key = _get_bot_key(sender_bot)
            _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
            logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} ({e}).")
            return None, []
        err_str = str(e).lower()
        if "can't parse entities" in err_str or "find end tag" in err_str:
            common_args["parse_mode"] = None
            common_args["caption"] = clean_html_tags(caption)
            try:
                sent_message = await _do_send(media_source)
            except Exception:
                pass
        if not sent_message:
            logger.warning(f"⚠️ TelegramBadRequest sending {ct_str} ({e}). Downloading file buffer fallback...")
            file_bytes, filename = (await _download_media_bytes(orig_fid)) if orig_fid else (None, "")
            if file_bytes:
                try:
                    sent_message = await _do_send(BufferedInputFile(file_bytes, filename=filename))
                except TelegramBadRequest as be:
                    if _is_chat_not_found_or_forbidden(be):
                        bot_key = _get_bot_key(sender_bot)
                        _mark_bot_channel_inaccessible(sender_bot, channel_id, be)
                        logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} on buffer send ({be}).")
                        return None, []
                    b_err_str = str(be).lower()
                    if "can't parse entities" in b_err_str or "find end tag" in b_err_str:
                        common_args["parse_mode"] = None
                        common_args["caption"] = clean_html_tags(caption)
                    else:
                        logger.warning(f"⚠️ Single media buffer send failed for channel {channel_id}: {be}. Falling back to text delivery...")
                        msg = await _send_single_text_fallback()
                        return msg, []
                except TelegramRetryAfter:
                    raise
                except Exception as ex:
                    if _is_chat_not_found_or_forbidden(ex):
                        bot_key = _get_bot_key(sender_bot)
                        _mark_bot_channel_inaccessible(sender_bot, channel_id, ex)
                        return None, []
                    logger.warning(f"Single media fallback failed for {orig_fid}: {ex}")
                    msg = await _send_single_text_fallback()
                    return msg, []
            else:
                msg = await _send_single_text_fallback()
                return msg, []
    except TelegramForbiddenError as e:
        bot_key = _get_bot_key(sender_bot)
        _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
        logger.warning(f"⚠️ [Archive] Bot {bot_key} forbidden on single media for channel {channel_id} ({e}).")
        return None, []
    except TelegramRetryAfter:
        raise
    except (TelegramNetworkError, asyncio.TimeoutError) as net_err:
        logger.warning(f"⚠️ Single archive media timeout to {channel_id}: {net_err}. Sending text fallback...")
        msg = await _send_single_text_fallback()
        return msg, []
    except Exception as e:
        if _is_chat_not_found_or_forbidden(e):
            bot_key = _get_bot_key(sender_bot)
            _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
            logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} ({e}).")
            return None, []
        logger.warning(f"⚠️ Failed to send single archive media ({ct_str}) to channel {channel_id}: {e}")
        msg = await _send_single_text_fallback()
        return msg, []

    new_files_data = []
    if sent_message:
        fid = None
        if sent_message.photo: fid = sent_message.photo[-1].file_id
        elif sent_message.video: fid = sent_message.video.file_id
        elif sent_message.animation: fid = sent_message.animation.file_id
        elif sent_message.document: fid = sent_message.document.file_id
        elif sent_message.audio: fid = sent_message.audio.file_id
        elif sent_message.voice: fid = sent_message.voice.file_id
        if fid:
            new_files_data.append(fid)
            if orig_fid:
                await add_file_mirror(orig_fid, 'tg_shadow', fid)
    return sent_message, new_files_data

async def _send_archive_media(sender_bot, channel_id: int, content: dict, content_type: str, text_to_send: str, header_text: str):
    bot_key = _get_bot_key(sender_bot)
    if (bot_key, channel_id) in _BOT_INACCESSIBLE_CHANNELS:
        return None, []

    for attempt in range(3):
        try:
            sent_message = None
            new_files_data = []
            ct_str = str(content_type).split('.')[-1].lower()
            has_media = bool(
                content.get('file_id')
                or content.get('media')
                or content.get('files')
                or ct_str in ('photo', 'video', 'animation', 'document', 'audio', 'voice', 'sticker', 'video_note', 'media_group')
            )
            if ct_str == 'media_group':
                sent_message, new_files_data = await _send_archive_media_group(sender_bot, channel_id, content, header_text)
                if sent_message is None and not new_files_data and (bot_key, channel_id) not in _BOT_INACCESSIBLE_CHANNELS:
                    sent_message, new_files_data = await _send_archive_single_media(sender_bot, channel_id, content, content_type, header_text)
            elif has_media:
                sent_message, new_files_data = await _send_archive_single_media(sender_bot, channel_id, content, content_type, header_text)
                if sent_message is None and not new_files_data and (bot_key, channel_id) not in _BOT_INACCESSIBLE_CHANNELS:
                    try:
                        safe_to_send = prepare_telegram_text(text_to_send, max_len=4096)
                        sent_message = await sender_bot.send_message(
                            chat_id=channel_id,
                            text=safe_to_send,
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                            request_timeout=30
                        )
                    except Exception:
                        pass
            else:
                try:
                    safe_to_send = prepare_telegram_text(text_to_send, max_len=4096)
                    sent_message = await sender_bot.send_message(
                        chat_id=channel_id,
                        text=safe_to_send,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        request_timeout=30
                    )
                except TelegramBadRequest as parse_err:
                    if _is_chat_not_found_or_forbidden(parse_err):
                        _mark_bot_channel_inaccessible(sender_bot, channel_id, parse_err)
                        return None, []
                    err_msg = str(parse_err).lower()
                    if "can't parse entities" in err_msg or "find end tag" in err_msg or "tag" in err_msg or "too long" in err_msg:
                        logger.warning(f"Archive text HTML rejected for {channel_id}, falling back to plain text: {parse_err}")
                        plain_txt = clean_html_tags(text_to_send)
                        if len(plain_txt) > 4096:
                            plain_txt = plain_txt[:4090] + "..."
                        sent_message = await sender_bot.send_message(
                            chat_id=channel_id,
                            text=plain_txt,
                            parse_mode=None,
                            disable_web_page_preview=True,
                            request_timeout=30
                        )
                    else:
                        raise
            return sent_message, new_files_data
        except (TelegramNetworkError, asyncio.TimeoutError, aiohttp.ClientError):
            if attempt < 2: await asyncio.sleep(2)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError as e:
            _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
            logger.warning(f"⚠️ [Archive] Bot {bot_key} forbidden on channel {channel_id}: {e}.")
            break
        except TelegramBadRequest as e:
            if _is_chat_not_found_or_forbidden(e):
                _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
                logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} ({e}).")
                break
            err_msg = str(e).lower()
            if "can't parse entities" in err_msg or "find end tag" in err_msg or "tag" in err_msg or "too long" in err_msg:
                try:
                    plain_text = clean_html_tags(text_to_send or "")
                    if len(plain_text) > 4096:
                        plain_text = plain_text[:4090] + "..."
                    sent_message = await sender_bot.send_message(
                        chat_id=channel_id,
                        text=plain_text,
                        parse_mode=None,
                        disable_web_page_preview=True,
                        request_timeout=30
                    )
                    return sent_message, new_files_data
                except Exception as ex2:
                    if _is_chat_not_found_or_forbidden(ex2):
                        _mark_bot_channel_inaccessible(sender_bot, channel_id, ex2)
                        break
            logger.warning(f"Archive TelegramBadRequest ({channel_id}): {e}")
            break
        except Exception as e:
            if _is_chat_not_found_or_forbidden(e):
                _mark_bot_channel_inaccessible(sender_bot, channel_id, e)
                logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot access channel {channel_id} ({e}).")
                break
            logger.warning(f"Archive media sending error on attempt {attempt}: {e}")
            break
    return None, []

def _format_archive_text_content(content: dict, header_text: str) -> str | None:
    content_type = content.get("type", "text")
    if content_type != 'text':
        return None

    text_content = convert_site_tags_to_telegram(content.get('text', ''))
    if 'poll_data' in content:
        poll_text = generate_poll_text_display(content['poll_data'])
        text_content = f"{text_content}\n\n{poll_text}".strip()

    final_text = f"{header_text}\n\n{text_content}".strip()
    return prepare_telegram_text(final_text, max_len=4096)

async def _update_archive_post_content(post_num: int, content: dict, content_type: str, new_files_data: list, sender_bot_id: int):
    from common.database import register_file_owner, update_post_content, get_post_by_num
    import json

    existing_post = await get_post_by_num(post_num)
    if existing_post and existing_post.get('content'):
        base_content = existing_post['content']
        if isinstance(base_content, str):
            try:
                base_content = json.loads(base_content)
            except Exception:
                base_content = content.copy()
        else:
            base_content = dict(base_content)
    else:
        base_content = content.copy()

    new_content = base_content
    new_content.pop('voice_bytes', None)
    new_content.pop('image_bytes', None)
    if content_type == 'media_group':
        new_content['media'] = new_files_data
        for f_info in new_files_data:
            if isinstance(f_info, dict) and 'file_id' in f_info:
                await register_file_owner(f_info['file_id'], sender_bot_id)
    elif new_files_data:
        new_content['file_id'] = new_files_data[0]
        await register_file_owner(new_files_data[0], sender_bot_id)
        if isinstance(new_files_data[0], str) and new_files_data[0].strip() and not new_files_data[0].strip().startswith('<'):
            fid0 = new_files_data[0]
            try:
                import hashlib as _hl
                from common.db_pool import get_pool, db_lock, db_transaction
                mtype0 = str(content_type or 'photo').split('.')[-1].lower()
                sha0 = _hl.sha256(fid0.encode('utf-8')).hexdigest()
                async with db_lock:
                    db = await get_pool()
                    if not db:
                        logger.warning(
                            "DB pool unavailable while registering archive media (post_num=%s, file_id=%s)",
                            post_num,
                            fid0,
                        )
                    else:
                        async with db_transaction(db):
                            await db.execute(
                                "INSERT OR IGNORE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, created_at) VALUES (?, ?, ?, ?, ?)",
                                (sha0, fid0, None, mtype0, time.time()),
                            )
                            async with db.execute(
                                "SELECT 1 FROM PostFiles WHERE post_num = ? AND original_file_id = ? LIMIT 1",
                                (post_num, fid0),
                            ) as cur_pf:
                                if (await cur_pf.fetchone()) is None:
                                    await db.execute(
                                        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url) VALUES (?, ?, ?, ?, ?, ?)",
                                        (post_num, mtype0, fid0, None, None, None),
                                    )
            except Exception as e:
                logger.warning(
                    "Failed to register archive media in FileRegistry/PostFiles (post_num=%s, file_id=%s): %s",
                    post_num,
                    fid0,
                    e,
                )
    await update_post_content(post_num, new_content)

async def post_archive_to_channel(bots: dict[str, Bot], file_path: str, board_id: str, thread_info: dict) -> None:
    cur_pub = int(ARCHIVE_CHANNEL_ID or 0)
    externally_patched = (
        cur_pub != _DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT
        and (_LAST_SYNCED_ARCHIVE_CHANNEL_ID is None or cur_pub != _LAST_SYNCED_ARCHIVE_CHANNEL_ID)
    )
    target_channel_id = await _resolve_public_archive_channel_id()
    if not target_channel_id:
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
        except OSError:
            pass
        return

    candidate_bots = _collect_archive_candidate_bots(
        bots=bots, board_id=board_id, prefer_archive_bot=True
    )
    if not candidate_bots:
        print("⛔ Ошибка: бот для постинга архивов не найден в списке активных ботов.")
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
        except OSError:
            pass
        return

    try:
        from aiogram.types import FSInputFile
        title = escape_html(thread_info.get('title', 'Без названия'))
        board_name = BOARD_CONFIG.get(board_id, {}).get('name', board_id)
        caption = (
            f"🗂 <b>Тред заархивирован</b>\n\n"
            f"<b>Доска:</b> {board_name}\n"
            f"<b>Заголовок:</b> {title}"
        )

        async def _try_send_archive_doc(chan_id: int) -> bool:
            for bot_instance in candidate_bots:
                bot_key = _get_bot_key(bot_instance)
                if (bot_key, chan_id) in _BOT_INACCESSIBLE_CHANNELS:
                    continue
                try:
                    document = FSInputFile(file_path)
                    await bot_instance.send_document(
                        chat_id=chan_id,
                        document=document,
                        caption=caption,
                        parse_mode="HTML",
                        request_timeout=60
                    )
                    if not externally_patched:
                        await record_archive_channel_success(chan_id)
                    print(f"✅ Архив треда '{title}' отправлен в канал {chan_id}.")
                    return True
                except Exception as e:
                    if _is_chat_not_found_or_forbidden(e):
                        _mark_bot_channel_inaccessible(bot_instance, chan_id, e)
                        logger.warning(f"⚠️ [Archive] Bot {bot_key} cannot send thread archive to channel {chan_id}: {e}")
                    else:
                        logger.warning(f"⚠️ Failed to send archive with bot {bot_key}: {e}")
            return False

        sent = await _try_send_archive_doc(target_channel_id)
        if not sent:
            all_inaccessible = all(
                (_get_bot_key(b), target_channel_id) in _BOT_INACCESSIBLE_CHANNELS
                for b in candidate_bots
            )
            if all_inaccessible and not externally_patched:
                failover_res = await handle_archive_channel_all_bots_failed(
                    target_channel_id,
                    _LAST_CHANNEL_ERRORS.get(target_channel_id, "all bots inaccessible"),
                    bots=bots,
                    all_bots_inaccessible=True,
                )
                new_pub_id = (failover_res.get("failover") or {}).get("new_public_channel_id")
                if new_pub_id and int(new_pub_id) != int(target_channel_id):
                    sent = await _try_send_archive_doc(int(new_pub_id))
            elif all_inaccessible:
                _INACCESSIBLE_CHANNELS.add(target_channel_id)

        if not sent:
            print(f"⛔ Не удалось отправить архив треда '{title}' в канал {target_channel_id} всеми доступными ботами.")
    except Exception as e:
        print(f"⛔ Критическая ошибка при отправке архива треда в канал: {e}")
    finally:
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
                print(f"🗑️ Временный файл архива удален: {file_path}")
        except Exception as e:
            print(f"⚠️ Не удалось удалить временный файл {file_path}: {e}")

def _sync_generate_thread_archive(board_id: str, thread_id: str, thread_info: dict, posts_data: list[dict]) -> str | None:
    """
    Синхронная, потокобезопасная функция для генерации HTML-архива.
    Работает только с переданными ей данными постов.
    """
    try:
        title = escape_html(thread_info.get('title', 'Без названия'))
        filepath = os.path.join(DATA_DIR, f"archive_{board_id}_{thread_id}.html")
        html_style = """
        <style>
            body { font-family: sans-serif; background-color: #f0f0f0; color: #333; line-height: 1.6; margin: 20px; }
            .container { max-width: 800px; margin: auto; background-color: #fff; padding: 20px; border-radius: 5px; box-shadow: 0 0 10px rgba(0,0,0,0.1); }
            h1 { color: #d00; border-bottom: 2px solid #ccc; padding-bottom: 10px; }
            .post { border: 1px solid #ddd; padding: 10px; margin-bottom: 15px; border-radius: 4px; background-color: #fafafa; }
            .post-header { font-size: 0.9em; color: #888; margin-bottom: 10px; }
            .post-header b { color: #d00; }
            .post-content { white-space: pre-wrap; word-wrap: break-word; }
            .greentext { color: #789922; }
            .reply-link { color: #d00; text-decoration: none; }
        </style>
        """
        html_parts = [
            '<!DOCTYPE html>\n', '<html lang="ru">\n', '<head>\n', '    <meta charset="UTF-8">\n',
            f'    <title>Архив треда: {title}</title>\n', f'    {html_style}\n', '</head>\n',
            '<body>\n', '    <div class="container">\n', f'        <h1>{title}</h1>\n'
        ]
        for post_data in posts_data:
            content = post_data.get('content', {})
            post_num = content.get('post_num', 'N/A')
            timestamp_str = post_data.get('timestamp', '')
            try:
                timestamp_dt = datetime.fromisoformat(timestamp_str)
                timestamp_formatted = timestamp_dt.strftime('%Y-%m-%d %H:%M:%S timezone.utc')
            except (ValueError, TypeError):
                timestamp_formatted = "N/A"
            post_body = ""
            if content.get('type') == 'text':
                text = clean_html_tags(content.get('text', ''))
                lines = text.split('\n')
                formatted_lines = []
                for line in lines:
                    safe_line = escape_html(line)
                    if safe_line.strip().startswith('&gt;'):
                        formatted_lines.append(f'<span class="greentext">{safe_line}</span>')
                    else:
                        formatted_lines.append(safe_line)
                post_body = "<br>".join(formatted_lines)
            elif content.get('type') in ['photo', 'video', 'animation', 'document', 'audio']:
                media_type_map = {'photo': 'Изображение', 'video': 'Видео', 'animation': 'GIF', 'document': 'Документ', 'audio': 'Аудио'}
                media_type = media_type_map.get(content.get('type'), 'Медиа')
                caption = escape_html(clean_html_tags(content.get('caption', '')))
                post_body = f"<b>[{media_type}]</b><br>{caption}"
            else:
                 post_body = f"<i>[{content.get('type', 'Системное сообщение')}]</i>"
            reply_to = content.get('reply_to_post')
            reply_html = f'<a href="#{reply_to}" class="reply-link">&gt;&gt;{reply_to}</a><br>' if reply_to else ""
            html_parts.append(
                f'        <div class="post" id="{post_num}">\n'
                '            <div class="post-header">\n'
                f'                <b>Пост №{post_num}</b> - {timestamp_formatted}\n'
                '            </div>\n'
                '            <div class="post-content">\n'
                f'                {reply_html}{post_body}\n'
                '            </div>\n'
                '        </div>\n'
            )
        html_parts.extend(['    </div>\n', '</body>\n', '</html>\n'])
        final_html_content = "".join(html_parts)
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(final_html_content)
        print(f"✅ [{board_id}] Архив для треда {thread_id} сохранен в {filepath}")
        return filepath
    except Exception as e:
        import traceback
        print(f"⛔ [{board_id}] Ошибка генерации архива для треда {thread_id}: {e}\n{traceback.format_exc()}")
        return None

async def archive_thread(bots: dict[str, Bot], board_id: str, thread_id: str, thread_info: dict):

    posts_data_copy = []
    async with shared_state.storage_lock:
        post_nums = thread_info.get('posts', [])
        for post_num in post_nums:
            post_data = shared_state.messages_storage.get(post_num)
            if post_data:
                data_copy = {
                    'content': post_data.get('content', {}).copy(),
                    'timestamp': post_data.get('timestamp', datetime.now(timezone.utc)).isoformat()
                }
                posts_data_copy.append(data_copy)
    loop = asyncio.get_running_loop()
    filepath = await loop.run_in_executor(
        shared_state.save_executor,
        _sync_generate_thread_archive,
        board_id, thread_id, thread_info, posts_data_copy
    )
    if filepath:
        await post_archive_to_channel(bots, filepath, board_id, thread_info)
    try:
        from common.database import archive_thread_in_db
        await archive_thread_in_db(int(thread_id))
    except Exception as e:
        print(f"❌ Ошибка при архивации треда #{thread_id} в БД: {e}")

def _site_public_url(path: str | None) -> str | None:
    """Convert a relative site file path like /files/... to a full public URL."""
    if not path:
        return None
    url = str(path).strip()
    if not url:
        return None
    if url.startswith(("http://", "https://")):
        return url
    from common.config import SITE_PUBLIC_BASE_URL
    return SITE_PUBLIC_BASE_URL + url if url.startswith("/") else SITE_PUBLIC_BASE_URL + "/" + url


def _site_file_source(file_info: dict, prefer_url: bool = False) -> str | None:
    file_id = file_info.get("original_file_id") or file_info.get("file_id") or file_info.get("media")
    if isinstance(file_id, str) and file_id.startswith("shadowbanned"):
        file_id = None
    public_url = _site_public_url(file_info.get("original_url") or file_info.get("thumbnail_url"))
    source = public_url if prefer_url else file_id
    if not source:
        source = file_id or public_url
    return str(source) if source else None


def _site_file_send_type(file_info: dict) -> str | None:
    raw_type = str(file_info.get("type") or "").split(".")[-1].lower()
    filename = str(file_info.get("filename") or "").lower()
    if raw_type in {"image", "photo", "picture"}:
        return "photo"
    if raw_type in {"video", "video_note"}:
        return "video"
    if raw_type in {"gif", "animation"}:
        return "animation"
    if raw_type in {"audio", "voice"}:
        return "audio" if raw_type == "audio" else "voice"
    if raw_type in {"document", "file"}:
        return "document"
    if raw_type == "sticker":
        return "document"
    if filename.endswith((".jpg", ".jpeg", ".png")):
        return "photo"
    if filename.endswith((".mp4", ".mov", ".mkv", ".webm")):
        return "video" if not filename.endswith(".webm") else "document"
    if filename.endswith(".gif"):
        return "animation"
    if filename.endswith((".mp3", ".wav", ".ogg", ".opus")):
        return "audio"
    return "document"



async def post_special_num_to_channel(bots: dict[str, Bot], board_id: str, post_num: int, level: int, content: dict, author_id: int):
    """
    Отправляет уведомление о "счастливом" посте (гет/квадрипл/пентипл и т.д.) в канал архивов/новостей.
    Надежно обрабатывает все типы медиа, экранирует HTML и сохраняет связку копии в БД.
    """
    cur_pub = int(ARCHIVE_CHANNEL_ID or 0)
    externally_patched = (
        cur_pub != _DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT
        and (_LAST_SYNCED_ARCHIVE_CHANNEL_ID is None or cur_pub != _LAST_SYNCED_ARCHIVE_CHANNEL_ID)
    )
    target_channel_id = await _resolve_public_archive_channel_id()
    using_news_fallback = False
    if not target_channel_id or target_channel_id in _INACCESSIBLE_CHANNELS or target_channel_id in DEAD_ARCHIVE_CHANNEL_IDS:
        banned_ids: set[int] = set()
        try:
            banned_rows = await list_archive_channels(status="banned")
            banned_ids = {int(r["channel_id"]) for r in banned_rows}
        except Exception:
            pass
        fallback_news_id = _resolve_fallback_news_channel_id(banned_ids)
        if fallback_news_id and fallback_news_id != target_channel_id:
            logger.warning(
                "No active ARCHIVE_CHANNEL_ID for special post #%s; falling back to NEWS_CHANNEL_ID=%s.",
                post_num, fallback_news_id,
            )
            target_channel_id = fallback_news_id
            using_news_fallback = True
        else:
            logger.warning(
                "Skipping special post #%s (level=%s, board=%s): no active ARCHIVE_CHANNEL_ID or fallback NEWS_CHANNEL_ID/BEST_CHANNEL_ID available.",
                post_num, level, board_id,
            )
            return
    try:
        candidate_bots = _collect_archive_candidate_bots(
            bots=bots, board_id=board_id, prefer_archive_bot=False
        )

        if not candidate_bots:
            print(f"⛔ Ошибка [post_special_num_to_channel]: боты для постинга в канал архивов не найдены для поста #{post_num}.")
            return

        config = SPECIAL_NUMERALS_CONFIG.get(level, {'label': 'Get', 'emojis': ('🎯',)})
        emoji = random.choice(config['emojis'])
        label = config['label'].upper()
        board_name = BOARD_CONFIG.get(board_id, {}).get('name', board_id)

        header = f"{emoji} <b>{label} #{post_num}</b> {emoji}\n\n<b>Доска:</b> {board_name}\n"
        text_content = content.get('text') or content.get('caption') or ''
        safe_text = sanitize_html(text_content) if text_content else ''

        caption_text = f"{header}\n{safe_text}".strip() if safe_text else header.strip()
        content_type_str = str(content.get("type", "")).split('.')[-1].lower()

        file_id = content.get('file_id')
        if not file_id and content.get('files'):
            files = content.get('files')
            if isinstance(files, list) and files and isinstance(files[0], dict):
                file_id = files[0].get('file_id') or files[0].get('tg_file_id')
        if content_type_str == 'media_group' or not file_id:
            media_list = content.get('media', []) or content.get('files', [])
            if media_list and isinstance(media_list[0], dict):
                file_id = media_list[0].get('file_id') or media_list[0].get('tg_file_id')
                content_type_str = media_list[0].get('type', content_type_str or 'photo')

        final_caption = prepare_telegram_text(caption_text, max_len=1024)
        final_text_for_message = prepare_telegram_text(caption_text, max_len=4096)

        async def _send_special_to_chan(chan_id: int) -> bool:
            for archive_bot in candidate_bots:
                bot_key = _get_bot_key(archive_bot)
                if (bot_key, chan_id) in _BOT_INACCESSIBLE_CHANNELS:
                    continue
                for attempt in range(3):
                    try:
                        sent_msg = None
                        if content_type_str == 'photo' and file_id:
                            sent_msg = await archive_bot.send_photo(chan_id, file_id, caption=final_caption, parse_mode="HTML")
                        elif content_type_str == 'video' and file_id:
                            sent_msg = await archive_bot.send_video(chan_id, file_id, caption=final_caption, parse_mode="HTML")
                        elif content_type_str == 'animation' and file_id:
                            sent_msg = await archive_bot.send_animation(chan_id, file_id, caption=final_caption, parse_mode="HTML")
                        elif content_type_str == 'document' and file_id:
                            sent_msg = await archive_bot.send_document(chan_id, file_id, caption=final_caption, parse_mode="HTML")
                        elif content_type_str == 'audio' and file_id:
                            sent_msg = await archive_bot.send_audio(chan_id, file_id, caption=final_caption, parse_mode="HTML")
                        elif content_type_str == 'voice' and file_id:
                            await archive_bot.send_voice(chan_id, file_id)
                            sent_msg = await archive_bot.send_message(chan_id, final_caption, parse_mode="HTML", disable_web_page_preview=True)
                        elif content_type_str == 'sticker' and file_id:
                            await archive_bot.send_sticker(chan_id, file_id)
                            sent_msg = await archive_bot.send_message(chan_id, final_caption, parse_mode="HTML", disable_web_page_preview=True)
                        elif content_type_str == 'video_note' and file_id:
                            await archive_bot.send_video_note(chan_id, file_id)
                            sent_msg = await archive_bot.send_message(chan_id, final_caption, parse_mode="HTML", disable_web_page_preview=True)
                        else:
                            sent_msg = await archive_bot.send_message(chan_id, final_text_for_message, parse_mode="HTML", disable_web_page_preview=True)

                        if sent_msg:
                            try:
                                await add_channel_copy(post_num, chan_id, sent_msg.message_id)
                            except Exception:
                                pass
                            if not externally_patched and not using_news_fallback:
                                await record_archive_channel_success(chan_id)
                            print(f"✅ Уведомление о счастливом посте #{post_num} ({label}) отправлено в канал {chan_id}.")
                            return True

                    except (TelegramForbiddenError, TelegramBadRequest) as e:
                        if _is_chat_not_found_or_forbidden(e):
                            _mark_bot_channel_inaccessible(archive_bot, chan_id, e)
                            break
                        err_msg = str(e).lower()
                        if "can't parse entities" in err_msg or "find end tag" in err_msg or "tag" in err_msg:
                            try:
                                plain_txt = clean_html_tags(caption_text)
                                if len(plain_txt) > 4096:
                                    plain_txt = plain_txt[:4090] + "..."
                                sent_msg = await archive_bot.send_message(chan_id, plain_txt, parse_mode=None, disable_web_page_preview=True)
                                if sent_msg:
                                    try:
                                        await add_channel_copy(post_num, chan_id, sent_msg.message_id)
                                    except Exception:
                                        pass
                                    if not externally_patched and not using_news_fallback:
                                        await record_archive_channel_success(chan_id)
                                    return True
                            except Exception as ex_text:
                                if _is_chat_not_found_or_forbidden(ex_text):
                                    _mark_bot_channel_inaccessible(archive_bot, chan_id, ex_text)
                                    break
                        break
                    except TelegramRetryAfter as e:
                        await asyncio.sleep(e.retry_after + 1)
                    except (TelegramNetworkError, asyncio.TimeoutError, aiohttp.ClientError):
                        if attempt < 2:
                            await asyncio.sleep(1.0)
                    except Exception as e:
                        if _is_chat_not_found_or_forbidden(e):
                            _mark_bot_channel_inaccessible(archive_bot, chan_id, e)
                            break
                        logger.warning(f"Happy post #{post_num} attempt error: {e}")
                        break
            return False

        if await _send_special_to_chan(target_channel_id):
            return

        all_inaccessible = all(
            (_get_bot_key(b), target_channel_id) in _BOT_INACCESSIBLE_CHANNELS
            for b in candidate_bots
        )
        if all_inaccessible and not externally_patched and not using_news_fallback:
            failover_res = await handle_archive_channel_all_bots_failed(
                target_channel_id,
                _LAST_CHANNEL_ERRORS.get(target_channel_id, "all bots inaccessible"),
                bots=bots,
                all_bots_inaccessible=True,
            )
            new_pub_id = (failover_res.get("failover") or {}).get("new_public_channel_id")
            if new_pub_id and int(new_pub_id) != int(target_channel_id):
                await _send_special_to_chan(int(new_pub_id))
        elif all_inaccessible:
            _INACCESSIBLE_CHANNELS.add(target_channel_id)
            if using_news_fallback:
                logger.warning(
                    "Fallback NEWS_CHANNEL_ID=%s is inaccessible for all bots; caching as inaccessible.",
                    target_channel_id,
                )
    except Exception as e:
        import traceback
        print(f"⛔ Не удалось отправить счастливый пост #{post_num} в канал: {e}\n{traceback.format_exc()}")

async def _forward_post_to_realtime_archive(bot_instance: Bot, board_id: str, post_num: int, content: dict, is_shadow_muted: bool, stream: str = 'ru'):
    if is_shadow_muted:
        return
    from common.database import get_post_by_num

    check_post = await get_post_by_num(post_num)
    if not check_post:
        async with storage_lock:
            if post_num not in messages_storage:
                return

    g_bots = getattr(shared_state, 'GLOBAL_BOTS', {}) or {}
    all_bots = _collect_archive_candidate_bots(bots=None, board_id=board_id, primary_bot=bot_instance)

    if not all_bots:
        logger.warning(f"⚠️ [Archive] Нет доступных ботов для отправки поста #{post_num} в архив.")
        return

    sender_bot_id = getattr(all_bots[0], 'id', 0)
    lang = 'en' if board_id == 'int' else 'ru'

    header_text = _build_archive_header(board_id, post_num, content, lang)
    content_type = content.get("type", "text")
    text_to_send = _format_archive_text_content(content, header_text) or header_text

    target_channels = await _resolve_mirror_channels_for_delivery()
    if not target_channels:
        return

    db_updated = False
    processed_channels: set[int] = set()
    idx = 0
    while idx < len(target_channels):
        channel_id = int(target_channels[idx])
        idx += 1
        if not channel_id or channel_id == 0 or channel_id in _INACCESSIBLE_CHANNELS or channel_id in processed_channels:
            continue
        processed_channels.add(channel_id)
        try:
            from common.database import get_pool
            db = await get_pool()
            async with db.execute("SELECT 1 FROM ChannelCopies WHERE post_num = ? AND channel_id = ? LIMIT 1", (post_num, channel_id)) as cur:
                if await cur.fetchone():
                    continue
        except Exception:
            pass

        sent_message = None
        new_files_data = []
        for try_bot in all_bots:
            bot_key = _get_bot_key(try_bot)
            if (bot_key, channel_id) in _BOT_INACCESSIBLE_CHANNELS:
                continue
            sent_message, new_files_data = await _send_archive_media(try_bot, channel_id, content, content_type, text_to_send, header_text)
            if sent_message is not None:
                sender_bot_id = getattr(try_bot, 'id', sender_bot_id)
                break

        if sent_message:
            try:
                await add_channel_copy(post_num, channel_id, sent_message.message_id)
                await record_archive_channel_success(channel_id)
                if not db_updated and new_files_data:
                    await _update_archive_post_content(post_num, content, content_type, new_files_data, sender_bot_id)
                    db_updated = True
            except Exception:
                pass
        else:
            all_inaccessible = all((_get_bot_key(b), channel_id) in _BOT_INACCESSIBLE_CHANNELS for b in all_bots)
            err_detail = _LAST_CHANNEL_ERRORS.get(channel_id, "")
            res = await handle_archive_channel_all_bots_failed(
                channel_id,
                err_detail or f"All {len(all_bots)} bots inaccessible",
                bots=g_bots,
                all_bots_inaccessible=all_inaccessible,
            )
            new_pub_id = (res.get("failover") or {}).get("new_public_channel_id")
            if new_pub_id and int(new_pub_id) not in processed_channels and int(new_pub_id) not in target_channels:
                target_channels.append(int(new_pub_id))
            logger.warning(
                f"⚠️ [Archive] Пост #{post_num} не удалось доставить в канал {channel_id} — "
                f"все боты ({len(all_bots)}) недоступны (banned={res.get('banned')})."
            )
