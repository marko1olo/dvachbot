# -*- coding: utf-8 -*-
"""One-shot idempotent 18+ mega-launch announcer for /b/ and /sex/."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from typing import Any, Awaitable, Callable

from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

import banner_manager
import common.database as db_mod
import japanese_translator as jt
import post_helpers
import shared_state

UTC = timezone.utc
logger = logging.getLogger(__name__)

TARGET_BOARDS: tuple[str, ...] = ("b", "sex")
SHOWCASE_BOARDS: tuple[str, ...] = ("sex",)
LAUNCH_MASTER_SETTING_KEY = "hentai_18plus_mega_launch_v1_done"
LAUNCH_SETTING_KEYS: dict[str, str] = {
    "b": "hentai_18plus_mega_launch_v1_b_done",
    "sex": "hentai_18plus_mega_launch_v1_sex_done",
}
INTER_BOARD_DELAY_SEC = 2.0
MAX_SHOWCASE_ITEMS = 10

_LAUNCH_LOCK = shared_state.LazyStorageLock()

FetcherFn = Callable[[], Awaitable[str | None]]

SHOWCASE_FETCHERS: tuple[FetcherFn, ...] = (
    jt.get_nsfw_anime_image,
    jt.get_neko_nsfw_image,
    jt.get_yuri_image,
    jt.get_oppai_image,
    jt.get_ahegao_image,
    jt.get_maid_bikini_image,
    jt.get_milf_image,
    jt.get_succubus_image,
    jt.get_ass_thigh_image,
    jt.get_femboy_image,
)


def build_showcase_fetcher_tasks() -> list[FetcherFn]:
    """Returns the 10 diverse live 18+ image fetchers for the showcase album."""
    return list(SHOWCASE_FETCHERS)


def build_launch_announcement_text(board_id: str) -> str:
    """Builds a crisp <=950-char HTML notice fitting Telegram media captions cleanly."""
    from common.config import SITE_ONLINE
    web_ref = '<a href="https://tgach.top/h/">tgach.top/h/</a>' if SITE_ONLINE else "<code>tgach.top/h/</code>"
    if board_id == "sex":
        return (
            "🔞 <b>Обновили 18+ команды на /sex/</b>\n\n"
            "• <b>15 категорий:</b> "
            "<code>/fap</code> (<code>/hentai</code>), <code>/neko</code>, <code>/yuri</code>, "
            "<code>/oppai</code> (<code>/сиськи</code>), <code>/ahegao</code> (<code>/ахегао</code>), "
            "<code>/ass</code> (<code>/жопа</code>), <code>/maid</code> (<code>/бикини</code>), "
            "<code>/milf</code>, <code>/femboy</code> (<code>/трап</code>), <code>/succubus</code>, "
            "<code>/loli</code>, <code>/furrololi</code>, <code>/waifu</code>, <code>/gatari</code>, <code>/furry</code>\n"
            "• <b>Паки и комбо до 20 пикч:</b> <code>/neko 5 /oppai 5 /fap 10 подпись</code>\n"
            "• <b>/loli-рулетка</b> раз в час (до +250 ₪, с ксивой полковника без облавы), "
            f"<b>бонус-дроп</b> (+5 вайфу) и архив {web_ref}\n"
            "• <code>/nsfw on</code> — спойлеры | <code>/menu</code> — раздел 18+ | <code>/help hentai</code>"
        )
    return (
        f"ℹ️ <b>Аниме и 18+ команды на /{board_id}/ (/help hentai)</b>\n\n"
        "Доступны 15 категорий и комбо до <b>20</b> картинок: "
        "<code>/fap</code> (<code>/hentai</code>), <code>/neko</code>, <code>/yuri</code>, "
        "<code>/oppai</code> (<code>/сиськи</code>), <code>/ahegao</code> (<code>/ахегао</code>), "
        "<code>/ass</code> (<code>/жопа</code>), <code>/maid</code> (<code>/бикини</code>), "
        "<code>/milf</code>, <code>/femboy</code> (<code>/трап</code>), <code>/succubus</code>, "
        "<code>/loli</code>, <code>/furrololi</code>, <code>/waifu</code>, <code>/gatari</code>, <code>/furry</code>.\n"
        f"• Пример: <code>/neko 5 /oppai 5 подпись</code> • <code>/loli</code> рулетка до +250 ₪ • "
        f"архив {web_ref}\n"
        "• Спойлеры: <code>/nsfw on</code> • Быстрые кнопки: <code>/menu</code>"
    )


def build_launch_announcement_keyboard() -> InlineKeyboardMarkup:
    """Builds the interactive 18+ Hub inline keyboard using live main.py callbacks."""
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


def build_showcase_caption(board_id: str, item_count: int) -> str:
    """Builds a concise non-spammy caption for the /sex/ 18+ showcase album."""
    return (
        f"🔞 <b>/{board_id}/</b> — {item_count} арт. "
        "(<code>/fap</code>, <code>/neko</code>, <code>/yuri</code>, <code>/oppai</code>, "
        "<code>/ahegao</code>, <code>/maid</code>, <code>/milf</code>, <code>/succubus</code>, "
        "<code>/ass</code>, <code>/femboy</code>)"
    )


def build_showcase_content(
    downloads: list[tuple[bytes, str, str]],
    board_id: str,
) -> dict[str, Any] | None:
    """Converts downloaded (bytes, media_type, ext) tuples into a post content dict."""
    valid_items: list[tuple[bytes, str, str]] = []
    for entry in downloads:
        if not isinstance(entry, (tuple, list)) or len(entry) < 3:
            continue
        raw_bytes, raw_mtype, raw_ext = entry[0], entry[1], entry[2]
        if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
            continue
        valid_items.append((bytes(raw_bytes), str(raw_mtype or "photo").lower(), str(raw_ext or "jpg")))

    if not valid_items:
        return None

    capped_items = valid_items[:MAX_SHOWCASE_ITEMS]
    caption = build_showcase_caption(board_id, len(capped_items))

    if len(capped_items) == 1:
        ibytes, mtype, _ext = capped_items[0]
        single_type = mtype if mtype in ("photo", "video", "animation") else "photo"
        return {
            "type": single_type,
            "image_bytes": ibytes,
            "caption": caption,
            "is_nsfw": True,
            "is_system_message": True,
            "is_sage": True,
            "no_roast": True,
            "archive_allowed": True,
        }

    media_items: list[dict[str, Any]] = []
    for idx, (ibytes, mtype, ext) in enumerate(capped_items):
        tg_type = "video" if mtype in ("video", "animation") else "photo"
        clean_ext = ext.lstrip(".").lower() or ("mp4" if tg_type == "video" else "jpg")
        media_items.append({
            "type": tg_type,
            "media": BufferedInputFile(ibytes, filename=f"showcase_{board_id}_{idx}.{clean_ext}"),
        })

    return {
        "type": "media_group",
        "media": media_items,
        "caption": caption,
        "is_nsfw": True,
        "is_system_message": True,
        "is_sage": True,
        "no_roast": True,
        "archive_allowed": True,
    }


def _resolve_board_bot(bots: dict[str, Any] | None, board_id: str) -> Any:
    if not isinstance(bots, dict) or not bots:
        return None
    bot = bots.get(board_id) or bots.get("b")
    if bot is not None:
        return bot
    for candidate in bots.values():
        if candidate is not None:
            return candidate
    return None


async def _resolve_board_recipients(board_id: str) -> set[int]:
    b_data = shared_state.board_data.get(board_id, {})
    users_info = b_data.get("users", {}) if isinstance(b_data, dict) else {}
    raw_active = users_info.get("active", set()) if isinstance(users_info, dict) else set()
    raw_banned = users_info.get("banned", set()) if isinstance(users_info, dict) else set()
    active_users = {int(uid) for uid in (raw_active or set()) if int(uid) > 0}
    banned_users = {int(uid) for uid in (raw_banned or set()) if int(uid) > 0}

    if not active_users:
        try:
            db_subs = await db_mod.get_all_active_subscribers(board_id)
            active_users = {int(uid) for uid in db_subs if int(uid) > 0}
        except Exception as exc:
            logger.warning("[hentai_launch] Failed to read active subscribers for /%s/: %s", board_id, exc)

    if shared_state.ENABLE_MULTILANG and board_id != "int":
        try:
            stream_users = await db_mod.get_stream_active_users(board_id, "ru")
            active_users = active_users.intersection({int(uid) for uid in stream_users})
        except Exception as exc:
            logger.warning("[hentai_launch] Failed to filter stream users for /%s/: %s", board_id, exc)

    return active_users - banned_users


async def _fetch_launch_banner(bot_id: int | None) -> tuple[str, str | None, bytes | None]:
    for category in ("hentai", "spicy"):
        try:
            fname, fid, img_bytes = await banner_manager.get_banner_delivery_payload_async(
                category=category, bot_id=bot_id
            )
            if fid or img_bytes:
                return fname or "", fid, img_bytes
        except Exception as exc:
            logger.warning("[hentai_launch] Banner lookup failed for category=%s: %s", category, exc)
    return "", None, None


async def _collect_showcase_downloads(
    collect_downloads_fn: Callable[..., Awaitable[list[tuple[bytes, str, str]]]] | None,
    board_id: str,
) -> list[tuple[bytes, str, str]]:
    if not callable(collect_downloads_fn):
        return []
    fetcher_tasks = build_showcase_fetcher_tasks()
    try:
        downloads = await collect_downloads_fn(fetcher_tasks, board_id, 0, "launch_18plus_showcase")
        return list(downloads or [])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("[hentai_launch] Showcase download failed for /%s/: %s", board_id, exc)
        return []


async def _publish_announcement_post(bot: Any, board_id: str, recipients: set[int]) -> int:
    now = datetime.now(UTC)
    bot_id = getattr(bot, "id", None)
    valid_bot_id = bot_id if (isinstance(bot_id, int) and not isinstance(bot_id, bool) and bot_id > 0) else None
    fname, fid, img_bytes = await _fetch_launch_banner(valid_bot_id)
    is_media = bool(fid or img_bytes)
    media_type = ("video" if banner_manager.is_video_banner(fname) else "photo") if is_media else "text"

    text = build_launch_announcement_text(board_id)
    keyboard = build_launch_announcement_keyboard()
    content: dict[str, Any] = {
        "type": media_type,
        "file_id": fid if is_media else None,
        "image_bytes": img_bytes if is_media else None,
        "banner_filename": fname if is_media else None,
        "caption": text if is_media else None,
        "text": text,
        "is_system_message": True,
        "is_sage": True,
        "no_roast": True,
        "archive_allowed": True,
    }

    post_num = await db_mod.create_post(
        author_id=0, board_id=board_id, content=content,
        timestamp=now.timestamp(), is_from_site=False, stream="ru",
    )
    if not post_num:
        raise RuntimeError(f"create_post failed for board '{board_id}'")

    content["header"] = await post_helpers.format_header(board_id, post_num, author_id=0, stream="ru", is_system=True)
    await db_mod.update_post_content(post_num, content)

    ram_content = dict(content)
    ram_content.pop("image_bytes", None)
    async with shared_state.storage_lock:
        shared_state.messages_storage[post_num] = {
            "author_id": 0, "timestamp": now, "content": ram_content, "board_id": board_id
        }

    enqueued = await shared_state.enqueue_board_message(
        board_id,
        {"recipients": recipients, "content": content, "post_num": post_num, "board_id": board_id, "keyboard": keyboard},
    )
    if enqueued is False:
        raise RuntimeError(f"enqueue_board_message returned False for board '{board_id}'")
    return post_num


async def _launch_for_board(
    board_id: str,
    bot: Any,
    process_new_post_fn: Callable[..., Awaitable[int | None]],
    collect_downloads_fn: Callable[..., Awaitable[list[tuple[bytes, str, str]]]] | None,
) -> dict[str, Any]:
    setting_key = LAUNCH_SETTING_KEYS[board_id]
    post1_key = f"{setting_key}_post1"
    recipients = await _resolve_board_recipients(board_id)
    include_showcase = board_id in SHOWCASE_BOARDS
    downloads = (
        await _collect_showcase_downloads(collect_downloads_fn, board_id)
        if include_showcase
        else []
    )

    announce_post_num: int | None = None
    if await db_mod.get_system_setting(post1_key) != "1":
        announce_post_num = await _publish_announcement_post(bot, board_id, recipients)
        await db_mod.set_system_setting(post1_key, "1")

    showcase_post_num: int | None = None
    showcase_count = 0
    showcase_content = build_showcase_content(downloads, board_id) if include_showcase else None
    if showcase_content is not None:
        showcase_count = len(showcase_content["media"]) if showcase_content["type"] == "media_group" else 1
        showcase_post_num = await process_new_post_fn(shared_state.NewPostParams(
            bot_instance=bot, board_id=board_id, user_id=0, content=showcase_content,
            reply_to_post=None, is_shadow_muted=False, stream="ru",
        ))
        if showcase_post_num is None:
            raise RuntimeError(f"process_new_post_fn returned None for showcase on board '{board_id}'")

    await db_mod.set_system_setting(setting_key, "1")
    logger.info(
        "[hentai_launch] Completed launch broadcast for /%s/ (announce=#%s, showcase=#%s, items=%s, recipients=%s)",
        board_id, announce_post_num, showcase_post_num, showcase_count, len(recipients),
    )
    return {
        "status": "sent",
        "announce_post_num": announce_post_num,
        "showcase_post_num": showcase_post_num,
        "showcase_count": showcase_count,
        "recipients": len(recipients),
    }


async def run_one_shot_b_sex_launch_announcement(
    bots: dict,
    process_new_post_fn,
    collect_downloads_fn,
    *,
    startup_delay_sec: float = 20.0,
) -> dict[str, dict]:
    """
    One-time idempotent 18+ launch broadcast for /b/ and /sex/ (stream='ru').
    Marks each board done in SQLite SystemSettings only after its posts enqueue cleanly.
    """
    if startup_delay_sec > 0:
        await asyncio.sleep(startup_delay_sec)

    results: dict[str, dict] = {}
    async with _LAUNCH_LOCK:
        sent_previous_board = False
        for board_id in TARGET_BOARDS:
            setting_key = LAUNCH_SETTING_KEYS[board_id]
            already_done = await db_mod.get_system_setting(setting_key)
            if already_done == "1":
                results[board_id] = {"status": "skipped", "reason": "already_done"}
                continue

            if sent_previous_board:
                await asyncio.sleep(INTER_BOARD_DELAY_SEC)

            bot = _resolve_board_bot(bots, board_id)
            if bot is None:
                logger.warning("[hentai_launch] Skipping /%s/: no bot instance available", board_id)
                results[board_id] = {"status": "failed", "error": "no_bot_available"}
                continue

            try:
                results[board_id] = await _launch_for_board(
                    board_id=board_id,
                    bot=bot,
                    process_new_post_fn=process_new_post_fn,
                    collect_downloads_fn=collect_downloads_fn,
                )
                sent_previous_board = True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("[hentai_launch] Launch broadcast failed for /%s/: %s", board_id, exc)
                results[board_id] = {"status": "failed", "error": str(exc)}

        board_statuses = [
            await db_mod.get_system_setting(LAUNCH_SETTING_KEYS[b])
            for b in TARGET_BOARDS
        ]
        if all(status == "1" for status in board_statuses):
            await db_mod.set_system_setting(LAUNCH_MASTER_SETTING_KEY, "1")

    return results
