"""
Admin-only audit viewer for shadow-rejected content (/shadowlog & shlog:* callbacks).

Reads strictly from the isolated ``ShadowRejectLogs`` table and enforces
``is_admin`` authorization on every command and inline callback.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from html import escape as escape_html
from html import unescape as unescape_html
from typing import Any

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_helpers import is_admin
from common.anon_identity import (
    format_admin_target_identity,
    generate_anon_name,
    get_anon_id,
    resolve_admin_target_user_id,
)
from common.board_config import BOARD_CONFIG
from common.database import (
    add_or_activate_user,
    get_post_info_by_copy,
    log_global_event,
    remove_global_mute,
)
from common.db_pool import db_lock, db_transaction, get_pool
from common.shadow_reject_store import (
    get_shadow_reject_log_by_id,
    get_shadow_reject_logs,
    get_shadow_reject_stats,
    get_shadow_reject_user_summary,
)
from common.spam_filter import clear_in_memory_shadow_mutes
from shared_state import BOARDS, board_data, message_to_post, messages_storage, storage_lock

logger = logging.getLogger("shadow_audit")

shadow_audit_router = Router(name="shadow_audit")

_RE_HTML_LINK = re.compile(r'<a\s+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_RE_BR_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)
_RE_HTML_TAG = re.compile(r"<[^>]+>")
_PAGE_SIZE = 8


def _is_strict_admin(user_id: int | None, board_id: str | None) -> bool:
    if not user_id:
        return False
    b_id = board_id or "b"
    if is_admin(user_id, b_id):
        return True
    try:
        from common.config import ADMIN_IDS
        return int(user_id) in ADMIN_IDS
    except Exception:
        return False


def _format_age(ts: float, now_ts: float | None = None) -> str:
    now = now_ts if now_ts is not None else time.time()
    delta = max(0, int(now - ts))
    if delta < 60:
        return f"{delta}с назад"
    if delta < 3600:
        return f"{delta // 60}м назад"
    if delta < 86400:
        return f"{delta // 3600}ч {(delta % 3600) // 60}м назад"
    return f"{delta // 86400}д назад"


def _format_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%d.%m %H:%M UTC")


def _extract_readable_text(raw: str, max_len: int = 240) -> str:
    """Convert stored HTML/text into safe escaped plain preview preserving hidden URLs."""
    if not raw:
        return ""
    s = _RE_BR_TAG.sub("\n", raw)

    def _link_repl(m: re.Match[str]) -> str:
        href = unescape_html(m.group(1)).strip()
        anchor = _RE_HTML_TAG.sub("", unescape_html(m.group(2))).strip()
        if not anchor or anchor == href:
            return href
        return f"{anchor} [{href}]"

    s = _RE_HTML_LINK.sub(_link_repl, s)
    s = _RE_HTML_TAG.sub("", unescape_html(s))
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return escape_html(s)


def _content_badge(c_type: str, has_file: bool) -> str:
    icons = {
        "text": "💬",
        "photo": "🖼",
        "video": "🎬",
        "animation": "🎞",
        "sticker": "🃏",
        "document": "📎",
        "audio": "🎵",
        "voice": "🎙",
        "video_note": "⭕",
        "media_group": "🗂",
    }
    icon = icons.get(c_type, "📦")
    return f"{icon} {escape_html(c_type)}" + ("+" if (has_file and c_type == "text") else "")


async def _get_user_restriction_flags(user_id: int, board_id: str) -> dict[str, Any]:
    """Read current active mute & media-ban state across DB/RAM for user header."""
    now_ts = time.time()
    flags: dict[str, Any] = {
        "shadow_mute_exp": None,
        "shadow_mute_reason": "",
        "shadow_media": False,
        "shadow_gif": False,
        "shadow_sticker": False,
        "media_boards": [],
    }
    b_data = board_data.get(board_id, {})
    u_set = b_data.get("user_settings", {}).get(user_id, {})
    flags["shadow_media"] = bool(u_set.get("shadow_media"))
    flags["shadow_gif"] = bool(u_set.get("shadow_gif"))
    flags["shadow_sticker"] = bool(u_set.get("shadow_sticker"))

    async with db_lock:
        try:
            db = await get_pool()
            if db:
                async with db.execute(
                    """
                    SELECT expires_at, reason FROM Mutes
                    WHERE user_id = ? AND (board_id = ? OR board_id = 'ALL')
                      AND mute_type = 'shadow' AND expires_at > ?
                    ORDER BY expires_at DESC LIMIT 1
                    """,
                    (user_id, board_id, now_ts),
                ) as cur:
                    row = await cur.fetchone()
                    if row and row[0]:
                        flags["shadow_mute_exp"] = float(row[0])
                        flags["shadow_mute_reason"] = str(row[1] or "")
                async with db.execute(
                    """
                    SELECT board_id, shadow_ban_media, shadow_ban_gif, shadow_ban_sticker
                    FROM Users
                    WHERE user_id = ? AND (COALESCE(shadow_ban_media, 0) != 0
                        OR COALESCE(shadow_ban_gif, 0) != 0
                        OR COALESCE(shadow_ban_sticker, 0) != 0)
                    """,
                    (user_id,),
                ) as cur2:
                    for b_row in await cur2.fetchall():
                        flags["media_boards"].append(str(b_row[0]))
                        if b_row[1]:
                            flags["shadow_media"] = True
                        if b_row[2]:
                            flags["shadow_gif"] = True
                        if b_row[3]:
                            flags["shadow_sticker"] = True
        except Exception as e:
            logger.debug("_get_user_restriction_flags error: %s", e)
    return flags


async def _clear_media_bans_everywhere(target_id: int, admin_id: int, full_pardon: bool = False) -> None:
    if full_pardon:
        clear_in_memory_shadow_mutes(target_id)
        await remove_global_mute(target_id)

    for b in list(BOARDS) + ["ALL"]:
        b_d = board_data.get(b)
        if not b_d:
            continue
        if full_pardon:
            b_d.get("mutes", {}).pop(target_id, None)
            b_d.get("shadow_mutes", {}).pop(target_id, None)
            b_d.get("users", {}).get("banned", set()).discard(target_id)
            b_d.get("users", {}).get("active", set()).add(target_id)
        u_s = b_d.get("user_settings", {}).get(target_id)
        if isinstance(u_s, dict):
            u_s["shadow_media"] = False
            u_s["shadow_gif"] = False
            u_s["shadow_sticker"] = False

    async with db_lock:
        db = await get_pool()
        if db:
            async with db_transaction(db, immediate=True):
                await db.execute(
                    "UPDATE Users SET shadow_ban_media = 0, shadow_ban_gif = 0, shadow_ban_sticker = 0"
                    + (", cursed_until = 0, status = CASE WHEN status = 'banned' THEN 'active' ELSE status END" if full_pardon else "")
                    + " WHERE user_id = ?",
                    (target_id,),
                )
    if full_pardon:
        try:
            await add_or_activate_user(target_id, "b")
        except Exception:
            pass
        await log_global_event("bot", f"🔓 SHADOWLOG PARDON: Мод {admin_id} снял шедоумут и медиабан с {target_id}")
    else:
        await log_global_event("bot", f"🔊 SHADOWLOG UNBAN_MEDIA: Мод {admin_id} снял медиабан (shadow_ban_media=0) с {target_id}")


async def _render_overview(board_id: str, offset: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    now_ts = time.time()
    lines: list[str] = ["<b>👻 Лог теневых отбросов (все борды)</b>"]
    kb_rows: list[list[InlineKeyboardButton]] = []

    if offset == 0:
        stats = await get_shadow_reject_stats(hours=24, board_id=None, limit=6, now_ts=now_ts)
        if stats:
            lines.append("\n<u>📊 Активность за 24ч:</u>")
            stat_btns: list[InlineKeyboardButton] = []
            for st in stats:
                uid = st["user_id"]
                anon_tag = get_anon_id(uid)
                rsn = escape_html((st["last_reason"] or st["last_source"] or "—")[:45])
                lines.append(
                    f"• <b>[{anon_tag}]</b> <code>{uid}</code>: <b>{st['drop_count']}</b> шт "
                    f"({escape_html(st['boards'])}, {_format_age(st['last_ts'], now_ts)}) — <i>{rsn}</i>"
                )
                stat_btns.append(
                    InlineKeyboardButton(
                        text=f"[{anon_tag}] ({st['drop_count']})",
                        callback_data=f"shlog:u:{uid}:{board_id}:0",
                    )
                )
            for i in range(0, len(stat_btns), 2):
                kb_rows.append(stat_btns[i : i + 2])

    rows = await get_shadow_reject_logs(user_id=None, board_id=None, limit=_PAGE_SIZE + 1, offset=offset)
    has_next = len(rows) > _PAGE_SIZE
    page_rows = rows[:_PAGE_SIZE]

    if not page_rows:
        lines.append("\n<i>Записей теневых отбросов пока нет.</i>")
    else:
        lines.append(f"\n<u>📝 Последние отбросы (стр. {offset // _PAGE_SIZE + 1}):</u>")
        for r in page_rows:
            uid = r["user_id"]
            anon_tag = get_anon_id(uid)
            p_num = f"#{r['fake_post_num']} " if r["fake_post_num"] else ""
            badge = _content_badge(r["content_type"], bool(r["file_id"]))
            preview = _extract_readable_text(r["text_content"], max_len=140)
            rsn = escape_html((r["drop_reason"] or r["drop_source"] or "")[:55])
            body = f": «{preview}»" if preview else ""
            lines.append(
                f"\n<b>#{r['id']}</b> /{escape_html(r['board_id'])}/ {p_num}{badge} · "
                f"<b>[{anon_tag}]</b> <code>{uid}</code> · {_format_age(r['created_at'], now_ts)}\n"
                f"└ <i>{rsn}</i>{body}"
            )
        if offset > 0:
            # Show quick drilldown buttons for users on deeper pages too
            seen_u: list[int] = []
            for r in page_rows:
                if r["user_id"] not in seen_u:
                    seen_u.append(r["user_id"])
            u_btns = [
                InlineKeyboardButton(text=f"[{get_anon_id(u)}]", callback_data=f"shlog:u:{u}:{board_id}:0")
                for u in seen_u[:6]
            ]
            for i in range(0, len(u_btns), 3):
                kb_rows.append(u_btns[i : i + 3])

    nav: list[InlineKeyboardButton] = []
    if offset > 0:
        prev_off = max(0, offset - _PAGE_SIZE)
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"shlog:all:{board_id}:{prev_off}"))
    nav.append(InlineKeyboardButton(text="🔄 Обновить", callback_data=f"shlog:all:{board_id}:{offset}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"shlog:all:{board_id}:{offset + _PAGE_SIZE}"))
    kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data=f"admin_main_{board_id}")])

    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3940] + "\n…"
    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


async def _render_user_view(target_id: int, board_id: str, offset: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    now_ts = time.time()
    anon_name = generate_anon_name(target_id)
    summary = await get_shadow_reject_user_summary(target_id, now_ts=now_ts)
    flags = await _get_user_restriction_flags(target_id, board_id)

    status_bits: list[str] = []
    if flags["shadow_mute_exp"]:
        exp_ts = float(flags["shadow_mute_exp"])
        if exp_ts >= 4000000000:
            dur = "ВЕЧНЫЙ"
        else:
            mins = max(1, int((exp_ts - now_ts) // 60))
            dur = f"{mins // 60}ч {mins % 60}м" if mins >= 60 else f"{mins}м"
        status_bits.append(f"👻 Шедоумут ({dur}: {escape_html(flags['shadow_mute_reason'] or 'shadow')})")
    if flags["shadow_media"]:
        b_list = ",".join(flags["media_boards"]) if flags["media_boards"] else board_id
        status_bits.append(f"🔇 Медиабан ({escape_html(b_list)})")
    if flags["shadow_gif"]:
        status_bits.append("👾 NoGIF")
    if flags["shadow_sticker"]:
        status_bits.append("🃏 NoSticker")
    status_line = " | ".join(status_bits) if status_bits else "✅ Активных теневых ограничений сейчас нет"

    lines = [
        f"<b>👻 Шедоу-лог: {escape_html(anon_name)}</b> (<code>{target_id}</code>)",
        f"Статус: {status_line}",
        f"Отбросов: <b>{summary['count_24h']}</b> за 24ч · <b>{summary['count_7d']}</b> за 7д · всего <b>{summary['total']}</b>",
    ]

    rows = await get_shadow_reject_logs(user_id=target_id, board_id=None, limit=_PAGE_SIZE + 1, offset=offset)
    has_next = len(rows) > _PAGE_SIZE
    page_rows = rows[:_PAGE_SIZE]
    media_count = sum(1 for r in page_rows if r.get("file_id"))

    if not page_rows:
        lines.append("\n<i>Сохранённых отбросов пока нет.</i>")
    else:
        for r in page_rows:
            p_num = f"#{r['fake_post_num']} " if r["fake_post_num"] else ""
            badge = _content_badge(r["content_type"], bool(r["file_id"]))
            preview = _extract_readable_text(r["text_content"], max_len=260)
            rsn = escape_html((r["drop_reason"] or r["drop_source"] or "—")[:70])
            body = f"\n«{preview}»" if preview else ""
            lines.append(
                f"\n<b>#{r['id']}</b> /{escape_html(r['board_id'])}/ {p_num}{badge} · "
                f"{_format_utc(r['created_at'])} ({_format_age(r['created_at'], now_ts)})\n"
                f"Причина: <i>{rsn}</i>{body}"
            )

    kb_rows: list[list[InlineKeyboardButton]] = []
    act_row: list[InlineKeyboardButton] = []
    if media_count > 0:
        act_row.append(
            InlineKeyboardButton(
                text=f"📷 Показать медиа ({media_count})",
                callback_data=f"shlog:umedia:{target_id}:{board_id}:0",
            )
        )
    if flags["shadow_media"] or flags["shadow_gif"] or flags["shadow_sticker"]:
        act_row.append(
            InlineKeyboardButton(
                text="🔊 Снять медиабан",
                callback_data=f"shlog:unbanmedia:{target_id}:{board_id}",
            )
        )
    if act_row:
        kb_rows.append(act_row)

    if flags["shadow_mute_exp"] or flags["shadow_media"] or flags["shadow_gif"] or flags["shadow_sticker"]:
        kb_rows.append([
            InlineKeyboardButton(
                text="🔓 Полный Pardon (снять всё)",
                callback_data=f"shlog:pardon:{target_id}:{board_id}",
            )
        ])

    nav: list[InlineKeyboardButton] = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="◀️ Новее", callback_data=f"shlog:u:{target_id}:{board_id}:{max(0, offset - _PAGE_SIZE)}"))
    nav.append(InlineKeyboardButton(text="🔄", callback_data=f"shlog:u:{target_id}:{board_id}:{offset}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="Старее ▶️", callback_data=f"shlog:u:{target_id}:{board_id}:{offset + _PAGE_SIZE}"))
    kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton(text="⬅️ К общему логу", callback_data=f"shlog:all:{board_id}:0")])

    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3940] + "\n…"
    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


async def _send_single_tg_media(bot: Any, chat_id: int, c_type: str, file_id: str, caption: str) -> bool:
    senders = {
        "photo": lambda: bot.send_photo(chat_id, file_id, caption=caption, parse_mode="HTML"),
        "video": lambda: bot.send_video(chat_id, file_id, caption=caption, parse_mode="HTML"),
        "animation": lambda: bot.send_animation(chat_id, file_id, caption=caption, parse_mode="HTML"),
        "audio": lambda: bot.send_audio(chat_id, file_id, caption=caption, parse_mode="HTML"),
        "voice": lambda: bot.send_voice(chat_id, file_id, caption=caption, parse_mode="HTML"),
        "document": lambda: bot.send_document(chat_id, file_id, caption=caption, parse_mode="HTML"),
        "sticker": lambda: bot.send_sticker(chat_id, file_id),
        "video_note": lambda: bot.send_video_note(chat_id, file_id),
    }
    fn = senders.get(c_type) or senders["document"]
    try:
        await fn()
        if c_type in ("sticker", "video_note") and caption:
            await bot.send_message(chat_id, caption, parse_mode="HTML")
        return True
    except Exception:
        try:
            await bot.send_document(chat_id, file_id, caption=caption, parse_mode="HTML")
            return True
        except Exception:
            return False


async def _send_logged_media_item(bot: Any, chat_id: int, row: dict[str, Any]) -> int:
    """Send stored file(s) from one ShadowRejectLogs row to the requesting admin."""
    uid = row["user_id"]
    anon_tag = get_anon_id(uid)
    rsn = escape_html((row["drop_reason"] or row["drop_source"] or "—")[:100])
    txt = _extract_readable_text(row["text_content"], max_len=400)
    header = (
        f"👻 <b>Отброс #{row['id']}</b> · /{escape_html(row['board_id'])}/ · "
        f"<b>[{anon_tag}]</b> (<code>{uid}</code>) · {_format_utc(row['created_at'])}\n"
        f"Причина: <i>{rsn}</i>"
    )
    if txt:
        header += f"\n\n{txt}"
    header = header[:980]

    sent_count = 0
    media_items = (row.get("meta") or {}).get("media_items") or []
    if row["content_type"] == "media_group" and isinstance(media_items, list) and media_items:
        for idx, item in enumerate(media_items[:5]):
            fid = item.get("file_id")
            if not fid:
                continue
            cap = header if idx == 0 else f"👻 Отброс #{row['id']} (файл {idx + 1}/{len(media_items)})"
            if await _send_single_tg_media(bot, chat_id, str(item.get("type") or "photo"), str(fid), cap):
                sent_count += 1
    elif row.get("file_id"):
        if await _send_single_tg_media(bot, chat_id, row["content_type"], str(row["file_id"]), header):
            sent_count += 1

    if sent_count == 0:
        await bot.send_message(
            chat_id,
            header + "\n\n⚠️ <i>Файл недоступен для пересылки (file_id устарел или отсутствует).</i>",
            parse_mode="HTML",
        )
    return sent_count


async def _resolve_replied_author_id(message: types.Message) -> int | None:
    reply_msg = message.reply_to_message
    if not reply_msg:
        return None
    key = (reply_msg.chat.id, reply_msg.message_id)
    post_num = None
    async with storage_lock:
        post_num = message_to_post.get(key)
        if post_num and post_num in messages_storage:
            aid = messages_storage[post_num].get("author_id")
            if aid:
                return int(aid)
    try:
        info = await get_post_info_by_copy(reply_msg.chat.id, reply_msg.message_id)
        if info and info[1]:
            return int(info[1])
    except Exception:
        pass
    return None


@shadow_audit_router.message(Command("shadowlog", "sl"))
async def cmd_shadowlog(message: types.Message, board_id: str | None = None, stream: str = "ru"):
    user_id = getattr(message.from_user, "id", None)
    b_id = board_id or "b"
    if not _is_strict_admin(user_id, b_id):
        try:
            await message.delete()
        except Exception:
            pass
        return

    parts = (message.text or message.caption or "").split()
    arg1 = parts[1].strip() if len(parts) > 1 else ""
    arg2 = parts[2].strip() if len(parts) > 2 else ""

    if arg1.startswith("#") and arg1[1:].isdecimal():
        row = await get_shadow_reject_log_by_id(int(arg1[1:]))
        if not row:
            await message.answer(f"Запись {escape_html(arg1)} не найдена.", parse_mode="HTML")
        else:
            await _send_logged_media_item(message.bot, message.chat.id, row)
    elif arg1.lower() in ("show", "item", "get") and arg2.lstrip("#").isdecimal():
        row = await get_shadow_reject_log_by_id(int(arg2.lstrip("#")))
        if not row:
            await message.answer(f"Запись #{arg2.lstrip('#')} не найдена.", parse_mode="HTML")
        else:
            await _send_logged_media_item(message.bot, message.chat.id, row)
    elif arg1.lower() == "media" and arg2.isdecimal():
        uid = int(arg2)
        media_rows = await get_shadow_reject_logs(user_id=uid, limit=5, media_only=True)
        if not media_rows:
            await message.answer(f"У <code>{uid}</code> нет отброшенных медиафайлов.", parse_mode="HTML")
        else:
            for mr in media_rows:
                await _send_logged_media_item(message.bot, message.chat.id, mr)
    elif arg1.isdecimal():
        text, kb = await _render_user_view(int(arg1), b_id, offset=0)
        await message.answer(text, reply_markup=kb, parse_mode="HTML")
    elif arg1:
        replied_uid = await _resolve_replied_author_id(message)
        if replied_uid:
            text, kb = await _render_user_view(replied_uid, b_id, offset=0)
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
        else:
            db = await get_pool()
            resolved_uid, candidates = await resolve_admin_target_user_id(
                db, arg1, b_id, allow_unknown_numeric=True
            )
            if resolved_uid is not None:
                text, kb = await _render_user_view(resolved_uid, b_id, offset=0)
                await message.answer(text, reply_markup=kb, parse_mode="HTML")
            elif len(candidates) > 1:
                cand_lines = "\n".join(
                    f"• {format_admin_target_identity(cid, stream=stream)}"
                    for cid in candidates[:10]
                )
                await message.answer(
                    f"⚠️ Найдено несколько пользователей с тегом <code>{escape_html(arg1)}</code>:\n"
                    f"{cand_lines}\n\n"
                    f"Укажите точный ID: <code>/shadowlog &lt;id&gt;</code>",
                    parse_mode="HTML",
                )
            else:
                await message.answer(
                    f"⚠️ Пользователь <code>{escape_html(arg1)}</code> не найден.",
                    parse_mode="HTML",
                )
    else:
        replied_uid = await _resolve_replied_author_id(message)
        if replied_uid:
            text, kb = await _render_user_view(replied_uid, b_id, offset=0)
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
        else:
            text, kb = await _render_overview(b_id, offset=0)
            await message.answer(text, reply_markup=kb, parse_mode="HTML")

    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


@shadow_audit_router.callback_query(F.data.startswith("shlog:"))
async def cb_shadowlog(callback: types.CallbackQuery, board_id: str | None = None):
    parts = (callback.data or "").split(":")
    if len(parts) < 3:
        await callback.answer("⚠️ Неверный формат", show_alert=True)
        return

    action = parts[1]
    b_id = board_id or "b"
    if action == "all" and len(parts) >= 3 and parts[2] in BOARD_CONFIG:
        b_id = parts[2]
    elif len(parts) >= 4 and parts[3] in BOARD_CONFIG:
        b_id = parts[3]

    admin_id = getattr(callback.from_user, "id", None)
    if not _is_strict_admin(admin_id, b_id):
        await callback.answer("⛔ Нет прав доступа.", show_alert=True)
        return

    if action == "all":
        offset = int(parts[3]) if len(parts) > 3 and parts[3].isdecimal() else 0
        text, kb = await _render_overview(b_id, offset=offset)
        try:
            await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                logger.debug("shlog:all edit error: %s", e)
        await callback.answer()
        return

    if not parts[2].isdecimal():
        await callback.answer("⚠️ Неверный user_id", show_alert=True)
        return
    target_id = int(parts[2])

    if action == "u":
        offset = int(parts[4]) if len(parts) > 4 and parts[4].isdecimal() else 0
        text, kb = await _render_user_view(target_id, b_id, offset=offset)
        try:
            await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                logger.debug("shlog:u edit error: %s", e)
        await callback.answer()
    elif action == "umedia":
        offset = int(parts[4]) if len(parts) > 4 and parts[4].isdecimal() else 0
        media_rows = await get_shadow_reject_logs(user_id=target_id, limit=5, offset=offset, media_only=True)
        if not media_rows:
            await callback.answer("Нет сохранённых медиа для этого юзера", show_alert=True)
            return
        await callback.answer("Отправляю скрытые медиа...")
        for mr in media_rows:
            await _send_logged_media_item(callback.bot, callback.message.chat.id, mr)
    elif action == "unbanmedia":
        await _clear_media_bans_everywhere(target_id, int(admin_id), full_pardon=False)
        text, kb = await _render_user_view(target_id, b_id, offset=0)
        try:
            await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest:
            pass
        await callback.answer("Медиабан снят", show_alert=True)
    elif action == "pardon":
        if target_id == admin_id:
            await callback.answer("⛔ Нельзя размутить самого себя.", show_alert=True)
            return
        await _clear_media_bans_everywhere(target_id, int(admin_id), full_pardon=True)
        text, kb = await _render_user_view(target_id, b_id, offset=0)
        try:
            await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest:
            pass
        await callback.answer("Шедоумут и медиабан сняты", show_alert=True)
    else:
        await callback.answer("⚠️ Неизвестное действие", show_alert=True)
