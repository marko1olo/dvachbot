# -*- coding: utf-8 -*-
"""Dedicated ~12h (+/-1h) 18+/anime promo broadcaster for /b/ and /sex/.

Alternates between:
- 'overview': full 15-category overview card with quick x5/x10/Hub inline buttons.
- 'detail': rotating deep-dive cards from help_text.HENTAI_INFO_TEXT_* (combos, /loli roulette,
  Russian aliases, /nsfw spoilers, waifu bonus drop, niche tags, archive).

Persists per-board state (last_sent_ts, next_mode, detail_idx) + cross-board _last_global
to survive restarts cleanly, respects MSK quiet hours (00:00-09:00), and retries on
backpressure without resetting the 11-13h timer.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import random
import time
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import banner_manager
import common.database as db_mod
import help_text
import post_helpers
import shared_state

UTC = timezone.utc
logger = logging.getLogger(__name__)

TARGET_BOARDS: tuple[str, ...] = ("b", "sex")
INTERVAL_MIN_SEC = 11 * 3600  # 11h
INTERVAL_MAX_SEC = 13 * 3600  # 13h
INITIAL_FIRST_RUN_MIN_SEC = 15 * 60   # 15m on cold start (no state yet)
INITIAL_FIRST_RUN_MAX_SEC = 30 * 60   # 30m
CROSS_BOARD_MIN_GAP_SEC = 2 * 3600    # >= 2h gap between /b/ and /sex/

_PROMO_STATE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "hentai_promo_broadcast_state.json"
)
_PROMO_DEFAULT_STATE_FILE = _PROMO_STATE_FILE


def _state_io_enabled() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") and _PROMO_STATE_FILE == _PROMO_DEFAULT_STATE_FILE:
        return False
    return True


def _load_state() -> dict[str, Any]:
    if not _state_io_enabled():
        return {}
    try:
        if os.path.exists(_PROMO_STATE_FILE):
            with open(_PROMO_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("[hentai_promo] Failed to load state: %s", exc)
    return {}


def _save_state(state: dict[str, Any]) -> None:
    if not _state_io_enabled():
        return
    try:
        state_dir = os.path.dirname(_PROMO_STATE_FILE)
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)
        tmp_path = f"{_PROMO_STATE_FILE}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp_path, _PROMO_STATE_FILE)
    except Exception as exc:
        logger.warning("[hentai_promo] Failed to save state: %s", exc)


def _get_pool_for_stream(stream: str) -> list[str]:
    if stream == "en":
        return list(help_text.HENTAI_INFO_TEXT_EN)
    if stream == "jp":
        return list(help_text.HENTAI_INFO_TEXT_JP)
    return list(help_text.HENTAI_INFO_TEXT_RU)


def select_promo_content(stream: str, mode: str, detail_idx: int) -> tuple[str, str, int]:
    """Selects promo text for 'overview' or 'detail' and returns (text, next_mode, next_detail_idx)."""
    pool = _get_pool_for_stream(stream)
    if not pool:
        return "", "overview", 0
    if mode == "detail" and len(pool) > 1:
        details = pool[1:]
        idx = int(detail_idx) % len(details)
        return details[idx], "overview", (idx + 1) % len(details)
    return pool[0], "detail", int(detail_idx)


def build_promo_keyboard(stream: str, mode: str) -> InlineKeyboardMarkup:
    """Builds verified inline buttons using live main.py callbacks."""
    if mode == "overview":
        if stream == "en":
            return InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="🔥 Hentai x5", callback_data="menu_hent5"),
                    InlineKeyboardButton(text="📦 Hentai x10", callback_data="menu_hent10"),
                ],
                [InlineKeyboardButton(text="🔞 All 15 Categories (Hub)", callback_data="menu_18hub")],
                [
                    InlineKeyboardButton(text="🐱 Neko x5", callback_data="menu_neko5"),
                    InlineKeyboardButton(text="🍭 Loli x5", callback_data="menu_loli5"),
                    InlineKeyboardButton(text="📖 18+ Guide", callback_data="help:hentai"),
                ],
            ])
        if stream == "jp":
            return InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="🔥 ヘンタイ x5", callback_data="menu_hent5"),
                    InlineKeyboardButton(text="📦 ヘンタイ x10", callback_data="menu_hent10"),
                ],
                [InlineKeyboardButton(text="🔞 全15カテゴリ (ハブ)", callback_data="menu_18hub")],
                [
                    InlineKeyboardButton(text="🐱 ネコ x5", callback_data="menu_neko5"),
                    InlineKeyboardButton(text="🍭 ロリ x5", callback_data="menu_loli5"),
                    InlineKeyboardButton(text="📖 18+ガイド", callback_data="help:hentai"),
                ],
            ])
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🔥 Хентай x5", callback_data="menu_hent5"),
                InlineKeyboardButton(text="📦 Хентай x10", callback_data="menu_hent10"),
            ],
            [InlineKeyboardButton(text="🔞 Все 15 категорий (Хаб)", callback_data="menu_18hub")],
            [
                InlineKeyboardButton(text="🐱 Нэко x5", callback_data="menu_neko5"),
                InlineKeyboardButton(text="🍭 Лоли x5", callback_data="menu_loli5"),
                InlineKeyboardButton(text="📖 Гайд 18+", callback_data="help:hentai"),
            ],
        ])

    if stream == "en":
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🔞 Hentai (/fap)", callback_data="menu_hent"),
                InlineKeyboardButton(text="🐱 Neko / Waifu", callback_data="menu_neko"),
            ],
            [
                InlineKeyboardButton(text="🍭 Loli (/loli)", callback_data="menu_loli"),
                InlineKeyboardButton(text="📖 18+ Guide", callback_data="help:hentai"),
            ],
        ])
    if stream == "jp":
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🔞 ヘンタイ (/fap)", callback_data="menu_hent"),
                InlineKeyboardButton(text="🐱 ネコ / 嫁", callback_data="menu_neko"),
            ],
            [
                InlineKeyboardButton(text="🍭 ロリ (/loli)", callback_data="menu_loli"),
                InlineKeyboardButton(text="📖 18+ガイド", callback_data="help:hentai"),
            ],
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔞 Хентай (/fap)", callback_data="menu_hent"),
            InlineKeyboardButton(text="🐱 Нэко / Вайфу", callback_data="menu_neko"),
        ],
        [
            InlineKeyboardButton(text="🍭 Лоли (/loli)", callback_data="menu_loli"),
            InlineKeyboardButton(text="📖 Гайд 18+", callback_data="help:hentai"),
        ],
    ])


async def _fetch_promo_banner(board_id: str, bots: dict[str, Any] | None) -> tuple[str, str | None, bytes | None]:
    g_bots = bots or getattr(shared_state, "GLOBAL_BOTS", {}) or {}
    target_bot = g_bots.get(board_id) or g_bots.get("b")
    b_bot_id = getattr(target_bot, "id", None)
    fname, fid, img_bytes = await banner_manager.get_banner_delivery_payload_async(
        category=["hentai", "spicy", "maid"],
        bot_id=b_bot_id,
    )
    if fid and b_bot_id and fname:
        scoped_fid = (
            banner_manager._BANNER_CACHE.get(f"{b_bot_id}:{fname}")
            or banner_manager._BANNER_CACHE.get(f"{b_bot_id}_{fname}")
        )
        if scoped_fid:
            fid = scoped_fid
        else:
            local_p = banner_manager.resolve_banner_path(fname) or (banner_manager.BANNERS_DIR / fname)
            if local_p.exists():
                try:
                    def _read_bytes(p_obj: Any) -> bytes:
                        with open(p_obj, "rb") as bf:
                            return bf.read()
                    img_bytes = await asyncio.to_thread(_read_bytes, local_p)
                    fid = None
                except Exception:
                    pass
    return fname or "", fid, img_bytes


async def _send_promo_for_board(
    board_id: str,
    bots: dict[str, Any] | None,
    mode: str,
    detail_idx: int,
) -> tuple[bool, str, int]:
    b_data = shared_state.board_data.get(board_id)
    if not isinstance(b_data, dict):
        return False, mode, detail_idx
    active_users = b_data.get("users", {}).get("active", set()) - b_data.get("users", {}).get("banned", set())
    if not active_users:
        return False, mode, detail_idx

    streams = ["ru", "en", "jp"] if shared_state.ENABLE_MULTILANG else ["ru"]
    sent_any = False
    next_mode = mode
    next_detail_idx = detail_idx
    now_dt = datetime.now(UTC)

    fname, fid, img_bytes = await _fetch_promo_banner(board_id, bots)
    is_media = bool(fid or img_bytes)
    media_type = ("video" if banner_manager.is_video_banner(fname) else "photo") if is_media else "text"

    for stream in streams:
        if shared_state.ENABLE_MULTILANG:
            stream_users = await db_mod.get_stream_active_users(board_id, stream)
            recipients = stream_users.intersection(active_users)
        else:
            recipients = active_users
        if not recipients:
            continue

        promo_text, cand_next_mode, cand_next_idx = select_promo_content(stream, mode, detail_idx)
        if not promo_text:
            continue
        keyboard = build_promo_keyboard(stream, mode)

        content: dict[str, Any] = {
            "type": media_type,
            "file_id": fid if is_media else None,
            "image_bytes": img_bytes if is_media else None,
            "banner_filename": fname if is_media else None,
            "caption": promo_text if is_media else None,
            "text": None if is_media else promo_text,
            "is_system_message": True,
            "is_sage": True,
            "archive_allowed": True,
        }
        post_num = await db_mod.create_post(
            board_id=board_id,
            author_id=0,
            content=content,
            timestamp=now_dt.timestamp(),
            is_from_site=False,
            stream=stream,
        )
        if not post_num:
            continue
        header = await post_helpers.format_header(board_id, post_num, stream=stream, is_system=True)
        content["header"] = f"### 18+ PROMO ###\n{header}"
        await db_mod.update_post_content(post_num, content)

        ram_content = dict(content)
        ram_content.pop("image_bytes", None)
        async with shared_state.storage_lock:
            shared_state.messages_storage[post_num] = {
                "author_id": 0,
                "timestamp": now_dt,
                "content": ram_content,
                "board_id": board_id,
            }

        await shared_state.enqueue_board_message(board_id, {
            "recipients": recipients,
            "content": content,
            "post_num": post_num,
            "board_id": board_id,
            "keyboard": keyboard,
        })
        sent_any = True
        if stream == "ru" or next_mode == mode:
            next_mode = cand_next_mode
            next_detail_idx = cand_next_idx
        logger.info(
            "[hentai_promo] /%s/ (%s, mode=%s) #%s enqueued for %s recipient(s).",
            board_id, stream, mode, post_num, len(recipients),
        )

    return sent_any, next_mode, next_detail_idx


async def _board_hentai_promo_worker(
    board_id: str,
    bots: dict[str, Any] | None,
    get_activity_fn=None,
) -> None:
    """Per-board ~12h (+/-1h) promo loop alternating overview and detailed 18+ cards."""
    stagger = 60 if board_id == "b" else 180
    await asyncio.sleep(stagger)
    pending_due = False
    while True:
        try:
            now_ts = time.time()
            state = _load_state()
            b_state = state.get(board_id, {}) if isinstance(state.get(board_id), dict) else {}
            last_sent_ts = float(b_state.get("last_sent_ts", 0.0) or 0.0)
            last_global_ts = float(state.get("_last_global", 0.0) or 0.0)
            mode = str(b_state.get("next_mode", "overview") or "overview")
            if mode not in ("overview", "detail"):
                mode = "overview"
            detail_idx = int(b_state.get("detail_idx", 0) or 0)

            if not pending_due:
                if last_sent_ts <= 0.0:
                    base_wait = float(random.randint(INITIAL_FIRST_RUN_MIN_SEC, INITIAL_FIRST_RUN_MAX_SEC))
                else:
                    target_interval = float(random.randint(INTERVAL_MIN_SEC, INTERVAL_MAX_SEC))
                    base_wait = max(0.0, (last_sent_ts + target_interval) - now_ts)
                global_gap_wait = max(0.0, (last_global_ts + CROSS_BOARD_MIN_GAP_SEC) - now_ts) if last_global_ts > 0.0 else 0.0
                delay = shared_state.adjust_delay_for_msk_night(max(base_wait, global_gap_wait), now_ts=now_ts)
                await asyncio.sleep(delay)

            # Re-check MSK quiet hours without discarding the due run
            night_wait = shared_state.adjust_delay_for_msk_night(0.0, now_ts=time.time())
            if night_wait > 0.0:
                pending_due = True
                await asyncio.sleep(max(60.0, night_wait))
                continue

            # Re-check cross-board gap atomically right before send (after sleep)
            state_now = _load_state()
            g_now = float(state_now.get("_last_global", 0.0) or 0.0)
            if g_now > 0.0 and (time.time() - g_now) < CROSS_BOARD_MIN_GAP_SEC:
                pending_due = True
                await asyncio.sleep(max(60.0, (g_now + CROSS_BOARD_MIN_GAP_SEC) - time.time()))
                continue

            queue = shared_state.message_queues.get(board_id)
            if queue and queue.qsize() > 0:
                pending_due = True
                logger.info("[hentai_promo] /%s/ queue busy (%s), retry in 5m.", board_id, queue.qsize())
                await asyncio.sleep(300)
                continue

            if len(shared_state.current_deliveries) > 3:
                pending_due = True
                logger.info("[hentai_promo] /%s/ high delivery load (%s), retry in 3m.", board_id, len(shared_state.current_deliveries))
                await asyncio.sleep(180)
                continue

            if callable(get_activity_fn):
                activity = await get_activity_fn(board_id, hours=24)
                if activity < 1:
                    pending_due = True
                    logger.info("[hentai_promo] /%s/ inactive (24h=%s), retry in 1h.", board_id, activity)
                    await asyncio.sleep(3600)
                    continue

            pending_due = False
            sent_any, next_mode, next_detail_idx = await _send_promo_for_board(
                board_id=board_id,
                bots=bots,
                mode=mode,
                detail_idx=detail_idx,
            )
            if sent_any:
                sent_ts = time.time()
                fresh = _load_state()
                fresh[board_id] = {
                    "last_sent_ts": sent_ts,
                    "next_mode": next_mode,
                    "detail_idx": next_detail_idx,
                }
                fresh["_last_global"] = sent_ts
                _save_state(fresh)
            else:
                await asyncio.sleep(1800)
        except asyncio.CancelledError:
            logger.info("[hentai_promo] Worker /%s/ stopped.", board_id)
            break
        except Exception as exc:
            logger.error("[hentai_promo] Worker /%s/ error: %s", board_id, exc, exc_info=True)
            await asyncio.sleep(300)


async def periodic_hentai_promo_broadcaster(
    bots: dict[str, Any] | None = None,
    get_activity_fn=None,
) -> None:
    """Starts dedicated ~12h (+/-1h) 18+ promo workers for /b/ and /sex/."""
    from common.task_manager import spawn_task

    active_targets = [bid for bid in TARGET_BOARDS if bid in shared_state.board_data]
    if not active_targets:
        active_targets = list(TARGET_BOARDS)
    logger.info("[hentai_promo] Starting dedicated ~12h 18+ promo workers for: %s", active_targets)
    tasks = [
        spawn_task(_board_hentai_promo_worker(bid, bots=bots, get_activity_fn=get_activity_fn))
        for bid in active_targets
    ]
    await asyncio.gather(*tasks)
