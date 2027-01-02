import os
import shared_state
import asyncio
import json
import time
from collections import OrderedDict, defaultdict, deque
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, InputMediaPhoto, InputMediaVideo, InputMediaDocument, InputMediaAudio, BufferedInputFile, LinkPreviewOptions
from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError, TelegramNetworkError, TelegramBadRequest, TelegramServerError
import aiohttp
import inspect
import re
from datetime import datetime, UTC
from common.text_utils import clean_html_tags, RE_YOU_PATTERN
from common.database import (
    get_post_by_num,
    get_post_copies,
    add_post_copies,
    add_collage_copies,
    get_file_owner_id,
    get_file_mirrors,
    add_file_mirror,
    register_file_owner,
    _json_serializer,
)
from common.bot_helpers import get_telegram_utf16_len
def is_ai_slop_content(content: dict | None = None, text: str | None = None) -> bool:
    from common.bot_helpers import is_ai_slop_content as _check_slop
    return _check_slop(content, text)
from common.config import (
    BOT_DELIVERY_MAX_CHUNK_SIZE,
)
from shared_state import *
from shared_state import _trim_post_copy_maps_unlocked, _trim_messages_storage_unlocked
from utils import split_text
import html
import logging
import __main__ as main
runtime_logger = getattr(main, 'runtime_logger', None) or logging.getLogger('runtime')

DELIVERY_MAX_CHUNK_SIZE = BOT_DELIVERY_MAX_CHUNK_SIZE

_BLOCKED_BAD_REQUEST_MARKERS = (
    "user_is_blocked",
    "chat not found",
    "user not found",
    "bot was blocked by the user",
    "user is deactivated",
    "bot_to_bot",
    "user_bot_to_bot_disabled",
    "group chat was deactivated",
)


def _is_blocked_bad_request(err_low: str) -> bool:
    return any(marker in err_low for marker in _BLOCKED_BAD_REQUEST_MARKERS)


def _extract_msg_file_and_thumb(msg_obj) -> tuple[str | None, str | None]:
    """Extract (file_id, thumbnail_file_id) from a sent Telegram Message."""
    if not msg_obj:
        return None, None
    p_attr = getattr(msg_obj, 'photo', None)
    if p_attr and hasattr(p_attr[-1], 'file_id') and isinstance(p_attr[-1].file_id, str):
        thumb_fid = p_attr[0].file_id if len(p_attr) > 1 and isinstance(getattr(p_attr[0], 'file_id', None), str) else None
        return p_attr[-1].file_id, thumb_fid
    for attr_name in ('video', 'animation', 'document', 'audio', 'voice'):
        attr = getattr(msg_obj, attr_name, None)
        fid = getattr(attr, 'file_id', None) if attr else None
        if isinstance(fid, str) and fid:
            t_obj = getattr(attr, 'thumbnail', None) or getattr(attr, 'thumb', None)
            t_fid = getattr(t_obj, 'file_id', None) if t_obj else None
            return fid, (t_fid if isinstance(t_fid, str) and t_fid else None)
    return None, None


def _build_collage_preview_jpeg_sync(src_bytes: bytes, max_side: int = 2048, quality: int = 90) -> bytes:
    """Create a Telegram-photo-safe (<=10MB, <=max_side px) JPEG preview from collage bytes."""
    import io
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(src_bytes)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode != "RGB":
            im = im.convert("RGB")
        w, h = im.size
        longest = max(w, h)
        if longest > max_side:
            scale = max_side / float(longest)
            im = im.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, subsampling=0, optimize=True)
        out = buf.getvalue()
        if len(out) > 9_400_000:
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=82, optimize=True)
            out = buf.getvalue()
        return out


def add_you_to_my_posts_fast(text: str, user_id: int, post_authors: dict[int, int]) -> str:
    """Улучшенная версия: не использует замок, защищена от порчи префиксов чисел постов."""
    if not text or ">>" not in text:
        return text

    matches = set(RE_YOU_PATTERN.findall(text))
    for post_str in matches:
        try:
            p_num = int(post_str)
            author_id = post_authors.get(p_num)
            if author_id and author_id > 0 and user_id > 0 and author_id == user_id:
                pattern = rf'>>{p_num}(?!\s*\(You\))(?!\d)'
                text = re.sub(pattern, f'>>{p_num} (You)', text)
        except ValueError:
            continue
    return text

from common.html_utils import escape_html, convert_site_tags_to_telegram, apply_greentext_formatting
from common.text_utils import generate_poll_text_display

def _format_quote_block(quote_info: dict | None) -> str | None:
    if not quote_info:
        return None
    quote_text_raw = quote_info.get('text') or quote_info.get('quote_text') or ''
    quote_text_clean = html.unescape(clean_html_tags(quote_text_raw) or '')

    quote_parts = []
    if quote_text_clean:
        if len(quote_text_clean) > 140:
            quote_text = escape_html(quote_text_clean[:140]) + "..."
        else:
            quote_text = escape_html(quote_text_clean)
        quote_parts.append(quote_text)

    files_in_quote = quote_info.get('files', [])
    if files_in_quote:
        def _get_ftype(f):
            return str(f.get('type') or '').split('.')[-1].lower()

        photo_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'photo')
        video_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'video')
        gif_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'animation')
        document_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'document')
        audio_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'audio')
        voice_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'voice')
        sticker_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'sticker')
        video_note_count = sum(1 for f in files_in_quote if _get_ftype(f) == 'video_note')
        known_quote_types = {'photo', 'video', 'animation', 'document', 'audio', 'voice', 'sticker', 'video_note'}
        other_count = sum(1 for f in files_in_quote if _get_ftype(f) not in known_quote_types)

        media_counts = []
        if photo_count > 0: media_counts.append(f"{photo_count} фото")
        if video_count > 0: media_counts.append(f"{video_count} видео")
        if gif_count > 0: media_counts.append(f"{gif_count} GIF")
        if document_count > 0: media_counts.append(f"{document_count} doc")
        if audio_count > 0: media_counts.append(f"{audio_count} audio")
        if voice_count > 0: media_counts.append(f"{voice_count} voice")
        if sticker_count > 0: media_counts.append(f"{sticker_count} sticker")
        if video_note_count > 0: media_counts.append(f"{video_note_count} video note")
        if other_count > 0: media_counts.append(f"{other_count} file")

        if media_counts:
            quote_parts.append(f"<i>[{', '.join(media_counts)}]</i>")

    final_quote_text = "\n".join(quote_parts).strip()
    if final_quote_text:
        return f"<blockquote expandable>{final_quote_text}</blockquote>"
    return None

def _format_reply_line(content: dict, user_id_for_context: int, reply_to_post_author_id: int | None, quote_info: dict | None) -> str | None:
    reply_to_post = content.get('reply_to_post')
    if not reply_to_post:
        return None
    is_author_match = (
        reply_to_post_author_id is not None
        and reply_to_post_author_id > 0
        and user_id_for_context > 0
        and user_id_for_context == reply_to_post_author_id
    )
    you_marker = " (You)" if is_author_match else ""
    reply_line = f">>{reply_to_post}{you_marker}"
    return reply_line if quote_info else f"<code>{escape_html(reply_line)}</code>"

def _format_reactions_block(post_data: dict) -> str | None:
    reactions_data = post_data.get('reactions')
    if not reactions_data and isinstance(post_data.get('content'), dict):
        reactions_data = post_data['content'].get('reactions')
    if not reactions_data:
        return None
    reaction_lines = []
    user_reactions = reactions_data.get('users', {})
    if isinstance(user_reactions, dict) and user_reactions:
        all_emojis = [emoji for user_emojis in user_reactions.values() for emoji in user_emojis if isinstance(user_emojis, (list, set))]
        if not all_emojis:
            return None
        categories = [
            POSITIVE_REACTIONS, LAUGHING_REACTIONS, THINKING_REACTIONS,
            SHOCK_REACTIONS, SAD_REACTIONS, NEGATIVE_REACTIONS, CLOWN_REACTION,
            POLITICAL_REACTIONS, SYMBOLIC_REACTIONS, INSULT_REACTIONS
        ]
        known_emojis = set().union(*categories)
        display_groups = {
            'positive': sorted([e for e in all_emojis if e in POSITIVE_REACTIONS]),
            'laughing': sorted([e for e in all_emojis if e in LAUGHING_REACTIONS]),
            'thinking': sorted([e for e in all_emojis if e in THINKING_REACTIONS]),
            'shock': sorted([e for e in all_emojis if e in SHOCK_REACTIONS]),
            'sad': sorted([e for e in all_emojis if e in SAD_REACTIONS]),
            'negative': sorted([e for e in all_emojis if e in NEGATIVE_REACTIONS]),
            'clown': sorted([e for e in all_emojis if e in CLOWN_REACTION]),
            'political': sorted([e for e in all_emojis if e in POLITICAL_REACTIONS]),
            'symbolic': sorted([e for e in all_emojis if e in SYMBOLIC_REACTIONS]),
            'insult': sorted([e for e in all_emojis if e in INSULT_REACTIONS]),
            'neutral': sorted([e for e in all_emojis if e not in known_emojis]),
        }
        for group_name, group_emojis in display_groups.items():
            if group_emojis:
                reaction_lines.append(escape_html("".join(group_emojis)))
    elif 'positive' in reactions_data or 'negative' in reactions_data:
        if reactions_data.get('positive'): reaction_lines.append(escape_html("".join(reactions_data['positive'])))
        if reactions_data.get('neutral'): reaction_lines.append(escape_html("".join(reactions_data['neutral'])))
        if reactions_data.get('negative'): reaction_lines.append(escape_html("".join(reactions_data['negative'])))
    if reaction_lines:
        return "\n".join(reaction_lines)
    return None

_THEATRICAL_PERSONA_BANNERS: tuple[str, ...] = (
    "🔥 КИБЕРЧЕД 🔥",
    "🔥 CYBERCHAD 🔥",
    "📻 ДЕЖУРНЫЙ ПО 5G 📻",
    "📻 5G WATCHMAN 📻",
    "📼 ОЛДФАГ-2007 📼",
    "📼 OLDFAG-2007 📼",
    "🪖 БАТЯ-ДОЗНАВАТЕЛЬ 🪖",
    "🪖 SGT. INTERROGATOR 🪖",
    "🚬 НОЧНОЙ ДУМЕР 🚬",
    "🚬 NIGHT DOOMER 🚬",
)

_THEATRICAL_CAPTION_RE = re.compile(
    r"(?i)(?:"
    r"разъ[её]б\s+(?:плейлиста\s+)?от\s+киберчеда|"
    r"приговор\s+киберчеда|"
    r"похороны\s+шиза\s+от\s+киберчеда|"
    r"выжигание\s+бреда\s+от\s+киберчеда|"
    r"голосовой\s+пропиздон\s+от\s+киберчеда|"
    r"карательный\s+войс\s+от\s+киберчеда|"
    r"голосовой\s+разбор\s+говнотрека\s+от\s+киберчеда|"
    r"прожарка\s+треклиста\s+от\s+киберчеда|"
    r"благоговение\s+киберчеда|"
    r"салют\s+киберчеда|"
    r"поч[её]тный\s+залп\s+киберчеда|"
    r"защита\s+владыки\s+от\s+киберчеда|"
    r"карательный\s+щит\s+киберчеда|"
    r"встречный\s+залп\s+киберчеда|"
    r"киберчед\s+(?:сн[её]с\s+ебало|обоссал\s+тейк|проехался\s+по|вытер\s+ноги|втащил\s+по|накрыл\s+тред|похоронил\s+твой|вырвал\s+наушники|прикрывает\s+тыл|зачистил\s+быканувшего)|"
    r"дежурн\w*\s+по\s+5[gг]|"
    r"дежурн\w*\s+из\s+бункера|"
    r"олдфаг\w*[\s-]*(?:с\s+)?2007|"
    r"бат[яиь]-?дознавател|"
    r"разнос\s+по\s+уставу\s+от\s+бати|"
    r"ночн\w*\s+думер\w*|"
    r"т[её]мн\w*\s+владык"
    r")"
)


def _is_ai_content(content: dict | None) -> bool:
    return bool(
        isinstance(content, dict)
        and (
            content.get('is_cyberchad')
            or content.get('is_ai_roast')
            or content.get('is_ai')
            or content.get('persona_id')
            or content.get('is_anchor')
            or content.get('is_ai_persona')
        )
    )


def _is_ai_voice_content(content: dict | None) -> bool:
    return bool(
        isinstance(content, dict)
        and content.get('type') == 'voice'
        and _is_ai_content(content)
    )


def _normalize_ai_voice_header(header_text: str, content: dict | None) -> str:
    if not header_text or not _is_ai_content(content):
        return header_text
    prefix = ""
    cleaned = header_text
    m_bayan = re.match(r"^(🪗\s*БАЯН\s*×\d+\s*\r?\n+)", cleaned)
    if m_bayan:
        prefix = m_bayan.group(1)
        cleaned = cleaned[m_bayan.end():]
    for banner in _THEATRICAL_PERSONA_BANNERS:
        if cleaned.startswith(banner):
            cleaned = cleaned[len(banner):].lstrip("\r\n ")
            break
    if prefix and not cleaned:
        return prefix.rstrip("\r\n ")
    return f"{prefix}{cleaned}"


def _is_theatrical_persona_caption(caption: str) -> bool:
    if not caption:
        return True
    try:
        from common.persona_roster import all_persona_voice_captions
        if caption in set(all_persona_voice_captions()):
            return True
    except Exception:
        pass
    return bool(_THEATRICAL_CAPTION_RE.search(caption))


def _format_main_text(content: dict) -> str | None:
    # Для голосовых сообщений Киберчеда не добавляем описания персонажей,
    # баннеры ролей или спойлерные транскрипты — только ссылка на тред/ответ при наличии.
    if _is_ai_voice_content(content):
        raw_cap = content.get('caption')
        if not raw_cap or not isinstance(raw_cap, str):
            return None

        clean_cap = raw_cap.strip()
        if "<tg-spoiler>" in clean_cap:
            clean_cap = re.sub(r'\s*<tg-spoiler>.*?</tg-spoiler>', '', clean_cap, flags=re.DOTALL).strip()

        thread_suffix = ""
        m_thread = re.search(r'(\n*🧵\s*<a\b[^>]*>.*?</a>)\s*$', clean_cap, flags=re.DOTALL)
        if m_thread:
            thread_suffix = m_thread.group(1).strip()
            clean_cap = clean_cap[:m_thread.start()].strip()

        reply_to_post = content.get('reply_to_post')
        if reply_to_post and clean_cap:
            clean_cap = re.sub(
                rf'\s*\((?:>>|&gt;&gt;){re.escape(str(reply_to_post))}(?:\s*\(You\))?\)\s*$',
                '',
                clean_cap,
            ).strip()
            if re.fullmatch(
                rf'(?:>>|&gt;&gt;){re.escape(str(reply_to_post))}(?:\s*\(You\))?',
                clean_cap,
            ):
                clean_cap = ""

        raw_transcript = str(content.get('roast_text') or content.get('text') or '').strip()
        is_transcript_dump = bool(
            clean_cap and (
                (raw_transcript and len(clean_cap) >= 80 and (
                    clean_cap == raw_transcript
                    or raw_transcript.startswith(clean_cap[:60])
                    or clean_cap.startswith(raw_transcript[:60])
                ))
                or len(clean_cap) > 160
            )
        )
        m_trailing_reply = re.search(r'\s*\(((?:>>|&gt;&gt;)\d+(?:\s*\(You\))?)\)\s*$', clean_cap)
        m_bare_reply = re.fullmatch(r'((?:>>|&gt;&gt;)\d+(?:\s*\(You\))?)', clean_cap)
        cap_check = clean_cap[:m_trailing_reply.start()].strip() if m_trailing_reply else clean_cap
        if not clean_cap or is_transcript_dump:
            base_cap = ""
        elif m_bare_reply:
            ref_raw = html.unescape(m_bare_reply.group(1))
            m_num = re.search(r'(\d+)', ref_raw)
            if reply_to_post and m_num and m_num.group(1) == str(reply_to_post):
                base_cap = ""
            else:
                base_cap = f"<code>{escape_html(ref_raw)}</code>"
        elif _is_theatrical_persona_caption(cap_check):
            if m_trailing_reply:
                ref_raw = html.unescape(m_trailing_reply.group(1))
                m_num = re.search(r'(\d+)', ref_raw)
                if reply_to_post and m_num and m_num.group(1) == str(reply_to_post):
                    base_cap = ""
                else:
                    base_cap = f"<code>{escape_html(ref_raw)}</code>"
            else:
                base_cap = ""
        else:
            base_cap = convert_site_tags_to_telegram(clean_cap).strip()
            if "<tg-spoiler>" in base_cap:
                base_cap = re.sub(r'\s*<tg-spoiler>.*?</tg-spoiler>', '', base_cap, flags=re.DOTALL).strip()

        if base_cap and thread_suffix:
            return f"{base_cap}\n\n{thread_suffix}"
        if thread_suffix:
            return thread_suffix
        return base_cap or None

    main_text_raw = content.get('text') or content.get('caption') or ''
    if not main_text_raw:
        return None
    poll_data = content.get('poll_data')
    if not poll_data:
         safe_text = main_text_raw
         text_with_tags = convert_site_tags_to_telegram(safe_text)
         return apply_greentext_formatting(text_with_tags)
    else:
         return convert_site_tags_to_telegram(main_text_raw)

async def _format_message_body(
    content: dict,
    user_id_for_context: int,
    post_data: dict,
    reply_to_post_author_id: int | None,
    quote_info: dict | None = None
) -> str:
    parts = []
    parts.append(_format_quote_block(quote_info))
    parts.append(_format_reply_line(content, user_id_for_context, reply_to_post_author_id, quote_info))
    parts.append(_format_reactions_block(post_data))

    poll_data = content.get('poll_data')
    if poll_data:
        parts.append(generate_poll_text_display(poll_data))

    parts.append(_format_main_text(content))

    return '\n\n'.join(filter(None, parts))

def _phase_time_budget_sec(delivery_phase: str) -> float:
    if delivery_phase == "priority":
        return PRIORITY_PHASE_BUDGET_SEC
    if delivery_phase in {"passive", "passive_slice"}:
        return PASSIVE_PHASE_BUDGET_SEC
    return 0.0

_RECENT_TIMEOUT_MAX = 2000
_RECENT_TIMEOUT_TTL_SEC = 300.0
_RECENT_TIMEOUT_UIDS: OrderedDict[int, float] = OrderedDict()
_MAX_TIMEOUT_RETRIES = 2


def _record_recent_timeout_uid(uid: int) -> None:
    now_t = time.monotonic()
    _RECENT_TIMEOUT_UIDS[uid] = now_t
    _RECENT_TIMEOUT_UIDS.move_to_end(uid)
    while len(_RECENT_TIMEOUT_UIDS) > _RECENT_TIMEOUT_MAX:
        _RECENT_TIMEOUT_UIDS.popitem(last=False)


def _deprioritize_recent_timeouts(uids: list[int]) -> list[int]:
    if not uids or not _RECENT_TIMEOUT_UIDS:
        return uids
    now_t = time.monotonic()
    healthy: list[int] = []
    stalled: list[int] = []
    expired: list[int] = []
    for uid in uids:
        ts = _RECENT_TIMEOUT_UIDS.get(uid)
        if ts is None:
            healthy.append(uid)
        elif now_t - ts > _RECENT_TIMEOUT_TTL_SEC:
            expired.append(uid)
            healthy.append(uid)
        else:
            stalled.append(uid)
    for uid in expired:
        _RECENT_TIMEOUT_UIDS.pop(uid, None)
    return healthy + stalled if stalled else uids


def _order_recipients_for_delivery(board_id: str, recipients) -> tuple[list[int], int, int]:
    from delivery_manager import _split_recipients_for_delivery
    priority, passive = _split_recipients_for_delivery(board_id, recipients)
    priority = _deprioritize_recent_timeouts(list(priority))
    passive = _deprioritize_recent_timeouts(list(passive))
    if not priority:
        return passive, 0, len(passive)
    return priority + passive, len(priority), len(passive)

class DeliveryResults(list):
    def __init__(self, values=(), remaining_recipients=None, interrupted_reason: str | None = None, stats: dict | None = None):
        super().__init__(values)
        self.remaining_recipients = set(remaining_recipients or ())
        self.interrupted_reason = interrupted_reason
        self.stats = stats or {}

async def _build_lie_media_content(content: dict, board_id: str) -> dict:
    from delivery_manager import (
        _lie_media_kind,
        _lie_allowed_send_types,
        _get_lie_archive_media,
    )
    ctype = str(content.get('type') or '').split('.')[-1].lower()
    avoid_post_num = content.get('post_num')
    if ctype == 'media_group':
        source_media = content.get('media') or []
        if not source_media:
            return content
        replaced_any = False
        lie_media = []
        used_file_ids = set()
        for item in source_media:
            if not isinstance(item, dict):
                lie_media.append(item)
                continue
            item_type = str(item.get('type') or '').split('.')[-1].lower()
            desired_kind = _lie_media_kind(item_type, item)
            allowed_types = _lie_allowed_send_types(item_type, media_group=True)
            if desired_kind and allowed_types:
                replacement = await _get_lie_archive_media(
                    board_id,
                    desired_kind,
                    allowed_types,
                    avoid_post_num,
                    used_file_ids,
                )
                if replacement:
                    new_item = {
                        'type': replacement['type'],
                        'file_id': replacement['file_id'],
                        'media': replacement['file_id'],
                    }
                    if replacement.get('filename'):
                        new_item['filename'] = replacement['filename']
                    if replacement.get('mime_type'):
                        new_item['mime_type'] = replacement['mime_type']
                    lie_media.append(new_item)
                    used_file_ids.add(replacement['file_id'])
                    replaced_any = True
                    continue
            lie_media.append(item.copy())
        if not replaced_any:
            return content
        lie_content = content.copy()
        lie_content['media'] = lie_media
        return lie_content

    desired_kind = _lie_media_kind(ctype, content)
    allowed_types = _lie_allowed_send_types(ctype)
    if not desired_kind or not allowed_types:
        return content
    replacement = await _get_lie_archive_media(board_id, desired_kind, allowed_types, avoid_post_num)
    if not replacement:
        return content
    lie_content = content.copy()
    lie_content['type'] = replacement['type']
    lie_content['file_id'] = replacement['file_id']
    lie_content.pop('image_url', None)
    lie_content.pop('image_bytes', None)
    lie_content.pop('media', None)
    if replacement.get('filename'):
        lie_content['filename'] = replacement['filename']
    if replacement.get('mime_type'):
        lie_content['mime_type'] = replacement['mime_type']
    return lie_content

class MessageBroadcaster:
    def __init__(self, config: shared_state.BroadcastConfig):
        self.bot_instance = config.bot_instance
        self.board_id = config.board_id
        self.recipients = config.recipients
        self.content = config.content
        self.reply_info = config.reply_info
        self.keyboard = config.keyboard
        self.verbose = config.verbose
        self.queue_enqueued_at = config.queue_enqueued_at
        self.queue_wait_sec = config.queue_wait_sec
        self.delivery_phase = config.delivery_phase
        self.delivery_original_recipients = config.delivery_original_recipients
        self.delivery_deferred_recipients = config.delivery_deferred_recipients

        # Instance state
        self.b_data = board_data.get(self.board_id) if self.board_id else None
        self.stats = {
            'success': 0,
            'ghosts': 0,
            'errors': 0,
            'blocks': 0,
            'retries': 0,
            'timeouts': 0,
            'priority_recipients': 0,
            'passive_recipients': 0,
        }
        self.media_url_text_fallback = False
        self.media_url_fallback_logged = False
        self.html_plain_fallback_logged = False
        self.media_group_fallback_to_text = False
        self.media_group_invalid_dimensions = False
        self.all_results = []
        self.blocked_users = set()
        self.mentioned_authors = {}
        self.post_data_copy = {}
        self.reply_to_post_author_id = None
        self.post_num_for_replies = None
        self.db_replies_map = {}
        self.common_formatted_body = None
        self.base_head_html = ""
        self.highlight_head_html = ""
        self.final_keyboard = self.keyboard
        self.post_num = self.content.get('post_num')
        self.base_header_text = "" if self.content.get('skip_post_header') else _normalize_ai_voice_header(self.content.get('header', ''), self.content)
        self.base_head_html = f"<i>{escape_html(html.unescape(self.base_header_text))}</i>" if self.base_header_text else ""
        self.raw_text = self.content.get('text') or self.content.get('caption') or ''
        # Переопределяется в _prepare_content_and_mentions, когда известен header.
        self.hide_check_text = (str(self.base_header_text or '') + " " + str(self.raw_text or '')).lower()
        self.content_for_common = self.content.copy()
        self.is_ai_content = is_ai_slop_content(self.content, self.raw_text)
        self._media_heal_lock = asyncio.Lock()
        self._raw_doc_upload_lock = asyncio.Lock()
        self._raw_prev_upload_lock = asyncio.Lock()
        self._media_probe_done = False
        self._healed_media_cache = {}
        self._persisted_file_ids = set()
        self._persist_file_id_retry_after: dict[Any, float] = {}
        self._persist_file_id_cooldown_sec: float = 30.0
        self._failed_media_ids = set()
        self._broadcast_downloaded_fb = None
        self._mg_orig_indices: list[int] | None = None

    async def broadcast(self) -> list:
        if not self.recipients or not self.content or 'type' not in self.content:
            return DeliveryResults([], remaining_recipients=set(), interrupted_reason=None)

        if not self.b_data:
            return DeliveryResults([], remaining_recipients=set(), interrupted_reason=None)

        banned_users_set = self.b_data.get('users', {}).get('banned', set())
        active_recipients = {
            uid for uid in self.recipients
            if uid > 0 and uid not in banned_users_set
        }
        if self.is_ai_content:
            users_settings = self.b_data.get('user_settings', {})
            active_recipients = {
                uid for uid in active_recipients
                if not (users_settings.get(uid, {}).get('disable_ai_roasts') or users_settings.get(uid, {}).get('hide_ai_slop'))
            }
        if not active_recipients:
            return DeliveryResults([], remaining_recipients=set(), interrupted_reason=None)

        original_recipients_count = self.delivery_original_recipients or len(active_recipients)
        ordered_recipients, priority_recipients_count, passive_recipients_count = _order_recipients_for_delivery(
            self.board_id, active_recipients
        )
        self.stats['priority_recipients'] = priority_recipients_count
        self.stats['passive_recipients'] = passive_recipients_count

        start_time = time.time()

        await self._prepare_content_and_mentions()

        remaining_recipients_for_later, interrupted_reason, phase_budget_sec = await self._process_delivery_queue(
            ordered_recipients, start_time
        )

        self._log_delivery_metrics(
            active_recipients,
            original_recipients_count,
            start_time,
            remaining_recipients_for_later,
            interrupted_reason,
            phase_budget_sec
        )

        _has_fid_now = (
            isinstance(self.content, dict)
            and isinstance(self.content.get("file_id"), str)
            and bool(self.content.get("file_id").strip())
            and not self.content.get("file_id").strip().startswith("<")
        )
        _has_more_recipients = bool(
            remaining_recipients_for_later or getattr(self, "delivery_deferred_recipients", None)
        )
        _has_prev_fid_now = (
            isinstance(self.content, dict)
            and isinstance(self.content.get("preview_file_id"), str)
            and bool(self.content.get("preview_file_id").strip())
            and not self.content.get("preview_file_id").strip().startswith("<")
        )
        _keep_volatile = bool(
            not _has_fid_now
            and (
                _has_more_recipients
                or self.stats["errors"] > 0
                or self.stats["timeouts"] > 0
                or interrupted_reason
            )
        )
        _keep_preview_bytes = bool(
            isinstance(self.content, dict)
            and self.content.get("is_collage")
            and self.content.get("is_nsfw")
            and not _has_prev_fid_now
            and _has_more_recipients
        )
        await self._save_copies_to_db(keep_volatile_bytes=_keep_volatile, keep_preview_bytes=_keep_preview_bytes)
        await self._remove_blocked_users()

        self._broadcast_downloaded_fb = None
        if self.post_num:
            try:
                async with storage_lock:
                    if self.post_num in messages_storage and isinstance(messages_storage[self.post_num], dict):
                        pcontent = messages_storage[self.post_num].get('content')
                        if isinstance(pcontent, dict):
                            stored_fid = pcontent.get('file_id') or messages_storage[self.post_num].get('file_id')
                            if isinstance(stored_fid, str) and stored_fid.strip() and not stored_fid.strip().startswith("<"):
                                pcontent.pop('image_bytes', None)
            except Exception:
                pass

        return DeliveryResults(
            self.all_results,
            remaining_recipients=remaining_recipients_for_later,
            interrupted_reason=interrupted_reason,
            stats=self.stats,
        )

    async def _prepare_content_and_mentions(self):
        if self.content.get('poll_data') and not self.final_keyboard:
            poll_options = self.content.get('poll_data', {}).get('options', [])
            if poll_options and self.post_num:
                buttons = []
                for i, option_text in enumerate(poll_options):
                    button_text = option_text[:60]
                    buttons.append(
                        InlineKeyboardButton(
                            text=button_text,
                            callback_data=f"poll_vote_{self.post_num}_{i}"
                        )
                    )
                self.final_keyboard = InlineKeyboardMarkup(inline_keyboard=[[btn] for btn in buttons])

        async with storage_lock:
            if self.post_num:
                post_data = messages_storage.get(self.post_num, {})
                if post_data:
                    self.post_data_copy = post_data.copy()
            reply_to_post_num = self.content.get('reply_to_post')
            if (reply_to_post_num is None or reply_to_post_num == "") and self.content.get('collage_parent_post'):
                reply_to_post_num = self.content.get('collage_parent_post')
            if reply_to_post_num is not None and reply_to_post_num != "":
                try:
                    reply_to_post_num = int(reply_to_post_num)
                except (TypeError, ValueError):
                    pass
                reply_p_data = messages_storage.get(reply_to_post_num, {})
                self.reply_to_post_author_id = reply_p_data.get('author_id')
                self.post_num_for_replies = reply_to_post_num

        if self.post_num_for_replies:
            if not self.reply_to_post_author_id:
                db_post = await get_post_by_num(self.post_num_for_replies)
                if db_post:
                    self.reply_to_post_author_id = db_post.get('author_id')
                    async with storage_lock:
                        if self.post_num_for_replies not in messages_storage:
                            c_data = db_post.get('content')
                            if isinstance(c_data, str):
                                try: c_data = json.loads(c_data)
                                except Exception: c_data = {}
                            if not isinstance(c_data, dict):
                                c_data = {}
                            ts_val = db_post.get("timestamp")
                            if isinstance(ts_val, (int, float)):
                                try:
                                    dt_val = datetime.fromtimestamp(max(0.0, min(float(ts_val), 4102444800.0)), tz=UTC)
                                except Exception:
                                    dt_val = datetime.now(UTC)
                            else:
                                dt_val = ts_val or datetime.now(UTC)
                            reactions_dict = c_data.get("reactions") if isinstance(c_data.get("reactions"), dict) else {"users": {}}
                            messages_storage[self.post_num_for_replies] = {
                                "author_id": db_post.get("author_id"),
                                "timestamp": dt_val,
                                "content": c_data,
                                "reactions": reactions_dict,
                                "board_id": db_post.get("board_id"),
                                "thread_id": db_post.get("thread_id"),
                                "reply_to_post_num": db_post.get("reply_to_post_num"),
                            }

            # Проверяем, есть ли полные копии в RAM для всех получателей.
            # Если нет в RAM или не хватает кого-то из recipients — подтягиваем из БД.
            needs_db_copies = False
            async with storage_lock:
                ram_copies = post_to_messages.get(self.post_num_for_replies)
                if not ram_copies:
                    needs_db_copies = True
                elif any(
                    uid not in ram_copies
                    and not (self.reply_info and self.reply_info.get(uid))
                    for uid in self.recipients
                ):
                    needs_db_copies = True

            if needs_db_copies:
                db_copies = await get_post_copies(self.post_num_for_replies)
                if db_copies:
                    # Group & sort message_ids per recipient so media_group / split-caption
                    # replies always anchor to the lowest (first) message_id even if SQLite
                    # returns rows unordered.
                    grouped_copies: dict[int, list[int]] = {}
                    for rec_id, msg_id in db_copies:
                        if rec_id is None or msg_id is None:
                            continue
                        try:
                            mid_int = int(msg_id)
                        except (TypeError, ValueError):
                            continue
                        if mid_int <= 0:
                            continue
                        grouped_copies.setdefault(rec_id, []).append(mid_int)

                    for rec_id, mids in grouped_copies.items():
                        mids_sorted = sorted(set(mids))
                        self.db_replies_map[rec_id] = mids_sorted[0]
                    async with storage_lock:
                        p_map = post_to_messages.setdefault(self.post_num_for_replies, {})
                        for rec_id, mids in grouped_copies.items():
                            mids_sorted = sorted(set(mids))
                            if rec_id not in p_map or not p_map.get(rec_id):
                                p_map[rec_id] = mids_sorted[0] if len(mids_sorted) == 1 else mids_sorted
                            for mid_int in mids_sorted:
                                message_to_post[(rec_id, mid_int)] = self.post_num_for_replies

        self.common_formatted_body = await _format_message_body(
            content=self.content_for_common,
            user_id_for_context=0,
            post_data=self.post_data_copy,
            reply_to_post_author_id=self.reply_to_post_author_id,
            quote_info=self.content_for_common.get('quote_info')
        )

        self.base_header_text = "" if self.content.get('skip_post_header') else _normalize_ai_voice_header(self.content.get('header', ''), self.content)
        highlight_header_text = self.base_header_text
        if "Пост" in highlight_header_text:
            highlight_header_text = highlight_header_text.replace("Пост", "🔴 Пост", 1)
        elif "Post" in highlight_header_text:
            highlight_header_text = highlight_header_text.replace("Post", "🔴 Post", 1)

        self.base_head_html = f"<i>{escape_html(html.unescape(self.base_header_text))}</i>" if self.base_header_text else ""
        self.highlight_head_html = f"<i>{escape_html(html.unescape(highlight_header_text))}</i>" if highlight_header_text else ""

        has_reply_markers = ">>" in self.raw_text
        self.users_settings = self.b_data.get('user_settings', {}) if self.b_data else {}
        # Текст для проверки /hide одинаков для всех получателей, а считался
        # заново в _send_one на каждого — конкатенация плюс .lower() по всему
        # телу поста. Готовим один раз на рассылку.
        self.hide_check_text = (self.base_header_text + " " + self.raw_text).lower()

        if has_reply_markers:
            mentions = RE_YOU_PATTERN.findall(self.raw_text)
            if mentions:
                missing_mentions = []
                async with storage_lock:
                    for m_num_str in mentions:
                        try:
                            m_num = int(m_num_str)
                            if m_num in messages_storage:
                                self.mentioned_authors[m_num] = messages_storage[m_num].get("author_id")
                            else:
                                missing_mentions.append(m_num)
                        except ValueError:
                            continue

                if missing_mentions:
                    for m_num in missing_mentions:
                        db_post = await get_post_by_num(m_num)
                        if db_post:
                            self.mentioned_authors[m_num] = db_post.get("author_id")

        await self._prewarm_cross_bot_media()

    def _invalidate_broken_banner_cache(self, failed_fid: str | None = None, banner_filename: str | None = None) -> bytes | None:
        """Удаляет битый banner file_id из banner_manager._BANNER_CACHE и при наличии читает оригинал с диска."""
        disk_bytes = None
        recovered_fname = banner_filename
        try:
            import banner_manager
            cache = getattr(banner_manager, "_BANNER_CACHE", None)
            by_fname = getattr(banner_manager, "_CACHE_BY_FILENAME", None)
            banners_dir = getattr(banner_manager, "BANNERS_DIR", None)
            dirty = False

            if isinstance(cache, dict) and failed_fid:
                for ck in list(cache.keys()):
                    val = cache.get(ck)
                    if val == failed_fid:
                        if not recovered_fname and isinstance(ck, str):
                            if "::" in ck:
                                recovered_fname = ck.rsplit("::", 1)[-1]
                            elif ":" in ck and not ck.startswith("pool:"):
                                recovered_fname = ck.split(":", 1)[-1]
                        cache.pop(ck, None)
                        dirty = True
            if isinstance(cache, dict) and recovered_fname:
                b_id = getattr(self.bot_instance, "id", None)
                for ck in list(cache.keys()):
                    if isinstance(ck, str) and (ck.endswith(f":{recovered_fname}") or ck.endswith(f"::{recovered_fname}")):
                        if not b_id or ck.startswith(f"{b_id}:") or ck.startswith(f"pool:{b_id}:") or cache.get(ck) == failed_fid:
                            cache.pop(ck, None)
                            dirty = True
            if isinstance(by_fname, dict):
                if failed_fid:
                    for fname_k in list(by_fname.keys()):
                        if by_fname.get(fname_k) == failed_fid:
                            if not recovered_fname:
                                recovered_fname = fname_k
                            by_fname.pop(fname_k, None)
                            dirty = True
                if recovered_fname and recovered_fname in by_fname and by_fname.get(recovered_fname) == failed_fid:
                    by_fname.pop(recovered_fname, None)
                    dirty = True

            if dirty:
                save_fn = getattr(banner_manager, "save_cache", None)
                if callable(save_fn):
                    try:
                        save_fn(force=True)
                    except TypeError:
                        save_fn()

            if recovered_fname and banners_dir:
                _safe_rfname = os.path.basename(str(recovered_fname).replace("\\", "/").strip())
                if _safe_rfname and _safe_rfname == str(recovered_fname).strip() and _safe_rfname not in (".", ".."):
                    _bdir_real = os.path.realpath(str(banners_dir))
                    candidate_real = os.path.realpath(os.path.join(_bdir_real, _safe_rfname))
                    if os.path.commonpath([_bdir_real, candidate_real]) == _bdir_real and os.path.isfile(candidate_real):
                        with open(candidate_real, "rb") as f:
                            disk_bytes = f.read()
        except Exception as e:
            runtime_logger.debug(f"_invalidate_broken_banner_cache skipped/failed: {e}")
        return disk_bytes

    def _update_banner_cache_after_heal(self, new_fid: str, banner_filename: str | None) -> None:
        if not new_fid or not banner_filename:
            return
        try:
            import banner_manager
            b_id = getattr(self.bot_instance, "id", None)
            cache = getattr(banner_manager, "_BANNER_CACHE", None)
            if isinstance(cache, dict) and b_id:
                cache[f"{b_id}:{banner_filename}"] = new_fid
                save_fn = getattr(banner_manager, "save_cache", None)
                if callable(save_fn):
                    save_fn()
        except Exception:
            pass

    async def _download_media_bytes_resilient(self, fid: str, banner_filename: str | None = None) -> tuple[bytes | None, str | None]:
        """Скачивает байты медиа: локальный баннер -> FileMirrors -> archive_manager -> multi-bot pool."""
        target_bot_id = getattr(self.bot_instance, "id", None)

        # 1. Если это баннер и оригинал лежит на диске — читаем локально без сетевых запросов
        if banner_filename:
            disk_bytes = self._invalidate_broken_banner_cache(fid, banner_filename)
            if disk_bytes:
                ext = os.path.splitext(banner_filename)[1].lstrip('.') or "jpg"
                return disk_bytes, f"banner.{ext}"
        else:
            disk_bytes = self._invalidate_broken_banner_cache(fid, None)
            if disk_bytes:
                return disk_bytes, "banner.jpg"

        # 2. Проверяем FileMirrors (bot-mirror или HTTP mirror)
        try:
            mirrors = await get_file_mirrors(fid)
            if isinstance(mirrors, dict):
                if target_bot_id:
                    bot_mirror_fid = mirrors.get(f"tg_bot_{target_bot_id}")
                    if bot_mirror_fid and bot_mirror_fid != fid:
                        # Возвращаем специальный маркер mirror_fid нельзя как bytes, проверяется отдельно в _lookup_bot_mirror
                        pass
                for m_type, m_url in mirrors.items():
                    if isinstance(m_url, str) and m_url.startswith("http"):
                        try:
                            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False), connector_owner=True) as sess:
                                async with sess.get(m_url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                                    if resp.status == 200:
                                        data = await resp.read()
                                        if data:
                                            return data, os.path.basename(m_url.split("?")[0]) or "media.dat"
                        except Exception:
                            pass
        except Exception:
            pass

        # 3. archive_manager._download_media_bytes (поддерживает URL, GLOBAL_BOTS и т.д.)
        try:
            from archive_manager import _download_media_bytes
            fb, fname = await _download_media_bytes(fid)
            if fb:
                return fb, fname
        except Exception:
            pass

        # 4. Multi-bot fallback через global_bot_pool (включая UPLOAD_BOT_POOL и известного owner_id)
        if fid and isinstance(fid, str) and not fid.startswith("http"):
            try:
                from common.bot_pool import global_bot_pool
                owner_id = await get_file_owner_id(fid)
                extra_bots = list(shared_state.GLOBAL_BOTS.values()) if hasattr(shared_state, "GLOBAL_BOTS") and isinstance(shared_state.GLOBAL_BOTS, dict) else []
                fb = await global_bot_pool.download_media_bytes_with_pool(
                    fid,
                    primary_bot=self.bot_instance,
                    owner_id=owner_id,
                    extra_bots=extra_bots,
                )
                if fb:
                    return fb, "media.dat"
            except Exception as pool_err:
                runtime_logger.debug(f"global_bot_pool download fallback failed for {fid[:16]}: {pool_err}")

        return None, None

    async def _lookup_bot_mirror(self, fid: str) -> str | None:
        target_bot_id = getattr(self.bot_instance, "id", None)
        if not fid or not target_bot_id or not isinstance(fid, str) or fid.startswith("http"):
            return None
        try:
            mirrors = await get_file_mirrors(fid)
            if isinstance(mirrors, dict):
                mirrored = mirrors.get(f"tg_bot_{target_bot_id}")
                if isinstance(mirrored, str) and mirrored and mirrored != fid:
                    return mirrored
        except Exception:
            pass
        return None

    async def _persist_uploaded_media_group_file_ids(self, uploaded_items: list[tuple[int, str, str]]) -> bool:
        """Атомарно заменяет заглушки/file_path в Posts.content['media'] на Telegram file_id и пишет FileRegistry + PostFiles."""
        if not self.post_num or not uploaded_items:
            return False
        valid_items = [
            (idx, str(m_type or "photo").split(".")[-1].lower(), fid)
            for idx, m_type, fid in uploaded_items
            if isinstance(idx, int) and idx >= 0 and isinstance(fid, str) and fid.strip() and not fid.strip().startswith("<")
        ]
        if not valid_items:
            return False
        async with self._media_heal_lock:
            pending_items = [t for t in valid_items if t[2] not in self._persisted_file_ids]
            if not pending_items:
                return True
            try:
                import hashlib
                from common.db_pool import get_pool, db_lock, db_transaction
                now_ts = time.time()
                async with db_lock:
                    db = await get_pool()
                    async with db_transaction(db):
                        async with db.execute(
                            "SELECT content FROM Posts WHERE post_num = ? LIMIT 1",
                            (self.post_num,),
                        ) as cur_post:
                            post_row = await cur_post.fetchone()
                        if not post_row:
                            return False
                        raw_content = post_row[0]
                        if isinstance(raw_content, str):
                            db_content = json.loads(raw_content)
                        elif isinstance(raw_content, dict):
                            db_content = dict(raw_content)
                        else:
                            return False
                        if not isinstance(db_content, dict):
                            return False
                        db_media = list(db_content.get("media") or []) if isinstance(db_content.get("media"), list) else []
                        content_changed = False
                        pf_rows_to_check: list[tuple[str, str]] = []
                        for idx, m_type, fid in pending_items:
                            pf_rows_to_check.append((m_type, fid))
                            while len(db_media) <= idx:
                                db_media.append({"type": m_type})
                                content_changed = True
                            cur_it = db_media[idx] if isinstance(db_media[idx], dict) else {"type": m_type}
                            existing_fid = cur_it.get("file_id") or cur_it.get("original_file_id")
                            existing_media = cur_it.get("media")
                            has_valid_existing = (
                                isinstance(existing_fid, str)
                                and bool(existing_fid.strip())
                                and not existing_fid.strip().startswith("<")
                                and existing_fid not in self._failed_media_ids
                            )
                            if has_valid_existing and existing_fid != fid:
                                continue
                            new_it = dict(cur_it)
                            new_it["type"] = m_type or new_it.get("type") or "photo"
                            new_it["file_id"] = fid
                            if isinstance(existing_media, str) and existing_media.strip().startswith("<"):
                                new_it.pop("media", None)
                            elif "media" in new_it and not (isinstance(existing_media, str) and not existing_media.strip().startswith("<")):
                                new_it.pop("media", None)
                            new_it.pop("file_path", None)
                            new_it.pop("image_bytes", None)
                            if new_it != cur_it:
                                db_media[idx] = new_it
                                content_changed = True
                        if content_changed:
                            db_content["media"] = db_media
                            db_content.pop("image_bytes", None)
                            db_content.pop("file_path", None)
                            await db.execute(
                                "UPDATE Posts SET content = ? WHERE post_num = ?",
                                (json.dumps(db_content, default=_json_serializer), self.post_num),
                            )
                        for m_type, fid in pf_rows_to_check:
                            sha_temp = hashlib.sha256(fid.encode("utf-8")).hexdigest()
                            await db.execute(
                                "INSERT OR IGNORE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, created_at) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (sha_temp, fid, None, m_type, now_ts),
                            )
                            async with db.execute(
                                "SELECT 1 FROM PostFiles WHERE post_num = ? AND original_file_id = ? LIMIT 1",
                                (self.post_num, fid),
                            ) as cur_pf:
                                if (await cur_pf.fetchone()) is None:
                                    await db.execute(
                                        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url) "
                                        "VALUES (?, ?, ?, ?, ?, ?)",
                                        (self.post_num, m_type, fid, None, None, None),
                                    )
                async with storage_lock:
                    if self.post_num in messages_storage and isinstance(messages_storage[self.post_num], dict):
                        p_content = messages_storage[self.post_num].get("content")
                        if isinstance(p_content, dict):
                            p_content["media"] = [dict(x) if isinstance(x, dict) else x for x in db_media]
                for _, _, fid in pending_items:
                    self._persisted_file_ids.add(fid)
                return True
            except Exception as exc:
                runtime_logger.warning(
                    "persist_uploaded_media_group_failed post=%s err=%s",
                    self.post_num,
                    exc,
                )
                return False

    async def _persist_uploaded_voice_file_id(self, new_fid: str) -> None:
        """Backward-compatible wrapper around _persist_uploaded_single_file_id for voice payloads."""
        await self._persist_uploaded_single_file_id(new_fid, media_type="voice")

    async def _persist_uploaded_single_file_id(
        self,
        new_fid: str,
        media_type: str | None = None,
        new_thumb_fid: str | None = None,
    ) -> None:
        """Атомарно сохраняет Telegram file_id загруженного медиа в Posts.content, FileRegistry и PostFiles."""
        parent_collage_pnum = 0
        if not self.post_num and isinstance(self.content, dict) and self.content.get("is_collage"):
            try:
                parent_collage_pnum = int(self.content.get("collage_parent_post") or 0)
            except (TypeError, ValueError):
                parent_collage_pnum = 0
        target_pnum = int(self.post_num or parent_collage_pnum or 0)
        if not target_pnum or target_pnum <= 0 or not new_fid or not isinstance(new_fid, str):
            return
        m_type = str(media_type or self.content.get("type") or "photo").split(".")[-1].lower()
        is_attached_collage = bool(not self.post_num and parent_collage_pnum > 0)
        _cooldown_key = (target_pnum, m_type)
        async with self._media_heal_lock:
            if new_fid in self._persisted_file_ids:
                return
            _retry_after_map = getattr(self, "_persist_file_id_retry_after", None)
            if isinstance(_retry_after_map, dict):
                _next_try_ts = _retry_after_map.get(_cooldown_key, 0.0)
                if _next_try_ts and time.monotonic() < _next_try_ts:
                    return
            try:
                import hashlib
                from common.db_pool import get_pool, db_lock, db_transaction
                effective_fid = new_fid
                sha_temp = hashlib.sha256(new_fid.encode("utf-8")).hexdigest()
                async with db_lock:
                    db = await get_pool()
                    async with db_transaction(db):
                        async with db.execute(
                            "SELECT content FROM Posts WHERE post_num = ? LIMIT 1",
                            (target_pnum,),
                        ) as cur_post:
                            post_row = await cur_post.fetchone()
                        if not post_row:
                            return
                        raw_content = post_row[0]
                        if isinstance(raw_content, str):
                            db_content = json.loads(raw_content)
                        elif isinstance(raw_content, dict):
                            db_content = dict(raw_content)
                        else:
                            return
                        if not isinstance(db_content, dict):
                            return
                        if is_attached_collage:
                            col_meta = dict(db_content.get("collage") or {}) if isinstance(db_content.get("collage"), dict) else {}
                            existing_fid = col_meta.get("file_id")
                            has_existing_fid = (
                                isinstance(existing_fid, str)
                                and bool(existing_fid.strip())
                                and not existing_fid.strip().startswith("<")
                            )
                            is_healing_failed = has_existing_fid and existing_fid in self._failed_media_ids
                            if has_existing_fid and existing_fid != new_fid and not is_healing_failed:
                                effective_fid = existing_fid
                            else:
                                col_meta.update({
                                    "type": "document",
                                    "file_id": new_fid,
                                    "filename": self.content.get("filename") or col_meta.get("filename"),
                                    "mime_type": self.content.get("mime_type") or col_meta.get("mime_type"),
                                    "is_nsfw": bool(self.content.get("is_nsfw")),
                                    "is_collage": True,
                                })
                                if new_thumb_fid and not col_meta.get("thumbnail_file_id"):
                                    col_meta["thumbnail_file_id"] = new_thumb_fid
                                db_content["collage"] = col_meta
                                await db.execute(
                                    "UPDATE Posts SET content = ? WHERE post_num = ?",
                                    (json.dumps(db_content, default=_json_serializer), target_pnum),
                                )
                                await db.execute(
                                    "INSERT OR IGNORE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, created_at) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (sha_temp, new_fid, new_thumb_fid, "document", time.time()),
                                )
                                cur_pf_col = await db.execute(
                                    "SELECT rowid FROM PostFiles WHERE post_num = ? AND original_file_id = ? LIMIT 1",
                                    (target_pnum, new_fid),
                                )
                                if (await cur_pf_col.fetchone()) is None:
                                    await db.execute(
                                        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url) "
                                        "VALUES (?, ?, ?, ?, ?, ?)",
                                        (target_pnum, "document", new_fid, new_thumb_fid, None, None),
                                    )
                        else:
                            existing_fid = db_content.get("file_id")
                            has_existing_fid = (
                                isinstance(existing_fid, str)
                                and bool(existing_fid.strip())
                                and not existing_fid.strip().startswith("<")
                            )
                            is_healing_failed = has_existing_fid and existing_fid in self._failed_media_ids
                            promoted_doc = (
                                m_type == "document"
                                and str(db_content.get("type") or "").split(".")[-1].lower() == "photo"
                            )
                            if has_existing_fid and existing_fid != new_fid and not is_healing_failed and not promoted_doc:
                                effective_fid = existing_fid
                            else:
                                content_changed = (
                                    existing_fid != new_fid
                                    or db_content.get("type") != m_type
                                    or bool(new_thumb_fid and not db_content.get("thumbnail_file_id"))
                                    or "voice_bytes" in db_content
                                    or "image_bytes" in db_content
                                    or "file_path" in db_content
                                )
                                db_content["type"] = m_type
                                db_content["file_id"] = new_fid
                                if new_thumb_fid and not db_content.get("thumbnail_file_id"):
                                    db_content["thumbnail_file_id"] = new_thumb_fid
                                db_content.pop("voice_bytes", None)
                                db_content.pop("image_bytes", None)
                                db_content.pop("file_path", None)
                                content_json = json.dumps(db_content, default=_json_serializer)
                                if content_changed:
                                    await db.execute(
                                        "UPDATE Posts SET content = ? WHERE post_num = ?",
                                        (content_json, target_pnum),
                                    )
                                await db.execute(
                                    "INSERT OR IGNORE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, created_at) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (sha_temp, new_fid, new_thumb_fid, m_type, time.time()),
                                )
                                cur_pf = await db.execute(
                                    "SELECT rowid, original_file_id FROM PostFiles WHERE post_num = ? AND (original_file_id = ? OR file_type = ?) LIMIT 1",
                                    (target_pnum, new_fid, m_type),
                                )
                                existing_pf = await cur_pf.fetchone()
                                if existing_pf is None:
                                    await db.execute(
                                        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url) "
                                        "VALUES (?, ?, ?, ?, ?, ?)",
                                        (target_pnum, m_type, new_fid, new_thumb_fid, None, None),
                                    )
                                elif is_healing_failed and existing_pf[1] != new_fid:
                                    await db.execute(
                                        "UPDATE PostFiles SET original_file_id = ?, thumbnail_file_id = COALESCE(?, thumbnail_file_id) WHERE rowid = ?",
                                        (new_fid, new_thumb_fid, existing_pf[0]),
                                    )

                async with storage_lock:
                    if target_pnum in messages_storage and isinstance(messages_storage[target_pnum], dict):
                        p_content = messages_storage[target_pnum].get("content")
                        if isinstance(p_content, dict):
                            if is_attached_collage:
                                p_col = dict(p_content.get("collage") or {}) if isinstance(p_content.get("collage"), dict) else {}
                                p_col.update({
                                    "type": "document",
                                    "file_id": effective_fid,
                                    "filename": self.content.get("filename") or p_col.get("filename"),
                                    "mime_type": self.content.get("mime_type") or p_col.get("mime_type"),
                                    "is_nsfw": bool(self.content.get("is_nsfw")),
                                    "is_collage": True,
                                })
                                if new_thumb_fid and not p_col.get("thumbnail_file_id"):
                                    p_col["thumbnail_file_id"] = new_thumb_fid
                                p_content["collage"] = p_col
                            else:
                                if (m_type == "document" and str(p_content.get("type") or "").split(".")[-1].lower() == "photo") or effective_fid == new_fid:
                                    p_content["type"] = m_type
                                p_content["file_id"] = effective_fid
                                if new_thumb_fid and not p_content.get("thumbnail_file_id"):
                                    p_content["thumbnail_file_id"] = new_thumb_fid
                                p_content.pop("voice_bytes", None)
                                p_content.pop("image_bytes", None)
                                p_content.pop("file_path", None)

                if isinstance(self.content, dict):
                    self.content["file_id"] = effective_fid
                    if new_thumb_fid and not self.content.get("thumbnail_file_id"):
                        self.content["thumbnail_file_id"] = new_thumb_fid
                    self.content.pop("voice_bytes", None)
                    self.content.pop("file_path", None)
                collage_fp_to_rm = None
                try:
                    if m_type == "document" and (is_attached_collage or (isinstance(self.content, dict) and self.content.get("is_collage"))):
                        raw_fname_c = str((self.content or {}).get("filename") or "collage.png")
                        for cand_ext in ("png", "jpg", "jpeg", "webp", os.path.splitext(raw_fname_c)[1].lstrip(".")):
                            if not cand_ext:
                                continue
                            cand_fp = os.path.join("data", "delivery_media", f"collage_{target_pnum}.{cand_ext}")
                            if os.path.isfile(cand_fp):
                                collage_fp_to_rm = cand_fp
                                break
                        if collage_fp_to_rm and os.path.isfile(collage_fp_to_rm):
                            os.remove(collage_fp_to_rm)
                except Exception as _col_rm_err:
                    runtime_logger.debug("collage_spool_cleanup_failed post=%s err=%s", target_pnum, _col_rm_err)
                if isinstance(self.content_for_common, dict):
                    self.content_for_common["file_id"] = effective_fid
                    if new_thumb_fid and not self.content_for_common.get("thumbnail_file_id"):
                        self.content_for_common["thumbnail_file_id"] = new_thumb_fid
                    self.content_for_common.pop("voice_bytes", None)
                    self.content_for_common.pop("file_path", None)
                self._persisted_file_ids.add(new_fid)
                self._persisted_file_ids.add(effective_fid)
                if isinstance(_retry_after_map, dict):
                    _retry_after_map.pop(_cooldown_key, None)
                    _retry_after_map.pop(new_fid, None)
                    _retry_after_map.pop(effective_fid, None)
            except Exception as exc:
                if isinstance(_retry_after_map, dict):
                    _cooldown = float(getattr(self, "_persist_file_id_cooldown_sec", 30.0))
                    _retry_after_map[_cooldown_key] = time.monotonic() + _cooldown
                runtime_logger.warning(
                    "persist_uploaded_single_file_id_failed post=%s type=%s err=%s",
                    target_pnum,
                    m_type,
                    exc,
                )

    def _build_collage_download_keyboard(self) -> InlineKeyboardMarkup | None:
        target_pnum = self.post_num
        if (not target_pnum or int(target_pnum) <= 0) and isinstance(self.content, dict):
            target_pnum = self.content.get("collage_parent_post")
        if not target_pnum or int(target_pnum) <= 0:
            return self.final_keyboard
        btn = InlineKeyboardButton(text="📄 Скачать HD-коллаж", callback_data=f"dl_collage:{int(target_pnum)}")
        base_rows = (
            list(self.final_keyboard.inline_keyboard)
            if (self.final_keyboard and getattr(self.final_keyboard, "inline_keyboard", None))
            else []
        )
        return InlineKeyboardMarkup(inline_keyboard=[*base_rows, [btn]])

    async def _persist_uploaded_preview_file_id(
        self,
        new_preview_fid: str,
        old_preview_fid: str | None = None,
    ) -> None:
        if not new_preview_fid or not isinstance(new_preview_fid, str):
            return
        target_bot_id = getattr(self.bot_instance, "id", None)
        if old_preview_fid and old_preview_fid != new_preview_fid:
            self._healed_media_cache[old_preview_fid] = new_preview_fid
        try:
            from common.task_manager import spawn_task
            if target_bot_id:
                spawn_task(register_file_owner(new_preview_fid, target_bot_id))
                if old_preview_fid and old_preview_fid != new_preview_fid and not old_preview_fid.startswith("http"):
                    spawn_task(add_file_mirror(old_preview_fid, f"tg_bot_{target_bot_id}", new_preview_fid))
        except Exception:
            pass
        if isinstance(self.content, dict):
            self.content["preview_file_id"] = new_preview_fid
        if isinstance(self.content_for_common, dict):
            self.content_for_common["preview_file_id"] = new_preview_fid
        parent_collage_pnum = 0
        if not self.post_num and isinstance(self.content, dict) and self.content.get("is_collage"):
            try:
                parent_collage_pnum = int(self.content.get("collage_parent_post") or 0)
            except (TypeError, ValueError):
                parent_collage_pnum = 0
        target_pnum = int(self.post_num or parent_collage_pnum or 0)
        is_attached_collage = bool(not self.post_num and parent_collage_pnum > 0)
        async with storage_lock:
            if target_pnum and target_pnum in messages_storage and isinstance(messages_storage[target_pnum], dict):
                p_content = messages_storage[target_pnum].get("content")
                if isinstance(p_content, dict):
                    if is_attached_collage:
                        p_col = dict(p_content.get("collage") or {}) if isinstance(p_content.get("collage"), dict) else {}
                        existing_mem = p_col.get("preview_file_id")
                        if not existing_mem or existing_mem in self._failed_media_ids:
                            p_col["preview_file_id"] = new_preview_fid
                            p_col.setdefault("is_collage", True)
                            p_content["collage"] = p_col
                    else:
                        existing_mem = p_content.get("preview_file_id")
                        if not existing_mem or existing_mem in self._failed_media_ids:
                            p_content["preview_file_id"] = new_preview_fid
        if target_pnum <= 0:
            return
        try:
            from common.db_pool import get_pool, db_lock, db_transaction
            async with db_lock:
                db = await get_pool()
                async with db_transaction(db):
                    async with db.execute(
                        "SELECT content FROM Posts WHERE post_num = ? LIMIT 1",
                        (target_pnum,),
                    ) as cur_post:
                        row = await cur_post.fetchone()
                    if not row:
                        return
                    raw_c = row[0]
                    db_c = json.loads(raw_c) if isinstance(raw_c, str) else (dict(raw_c) if isinstance(raw_c, dict) else None)
                    if not isinstance(db_c, dict):
                        return
                    if is_attached_collage:
                        col_meta = dict(db_c.get("collage") or {}) if isinstance(db_c.get("collage"), dict) else {}
                        existing_db_prev = col_meta.get("preview_file_id")
                        if (
                            isinstance(existing_db_prev, str)
                            and existing_db_prev.strip()
                            and not existing_db_prev.strip().startswith("<")
                            and existing_db_prev != new_preview_fid
                            and existing_db_prev not in self._failed_media_ids
                        ):
                            return
                        if existing_db_prev == new_preview_fid:
                            return
                        col_meta["preview_file_id"] = new_preview_fid
                        col_meta.setdefault("is_collage", True)
                        col_meta.setdefault("filename", self.content.get("filename"))
                        col_meta.setdefault("mime_type", self.content.get("mime_type"))
                        col_meta.setdefault("is_nsfw", bool(self.content.get("is_nsfw")))
                        db_c["collage"] = col_meta
                    else:
                        existing_db_prev = db_c.get("preview_file_id")
                        if (
                            isinstance(existing_db_prev, str)
                            and existing_db_prev.strip()
                            and not existing_db_prev.strip().startswith("<")
                            and existing_db_prev != new_preview_fid
                            and existing_db_prev not in self._failed_media_ids
                        ):
                            return
                        if existing_db_prev == new_preview_fid:
                            return
                        db_c["preview_file_id"] = new_preview_fid
                    db_c.pop("image_bytes", None)
                    db_c.pop("voice_bytes", None)
                    await db.execute(
                        "UPDATE Posts SET content = ? WHERE post_num = ?",
                        (json.dumps(db_c, default=_json_serializer), target_pnum),
                    )
        except Exception:
            pass

    async def _send_raw_media_singleflight(
        self,
        *,
        ct: str,
        file_source,
        send_kwargs: dict,
        current_content: dict,
        promoted_to_doc: bool,
    ):
        """Serializes the first raw BufferedInputFile upload so CHUNK_SIZE workers reuse its file_id."""
        send_method = getattr(self.bot_instance, f"send_{ct}", None)
        if not callable(send_method):
            return None
        if not isinstance(file_source, BufferedInputFile):
            send_kwargs[ct] = file_source
            res = send_method(**send_kwargs)
            return (await res) if inspect.isawaitable(res) else res

        async with self._raw_doc_upload_lock:
            cached_fid = self.content.get("file_id")
            if (
                isinstance(cached_fid, str)
                and cached_fid.strip()
                and not cached_fid.strip().startswith("<")
                and cached_fid not in self._failed_media_ids
            ):
                live_ct = str(self.content.get("type") or "").split('.')[-1].lower()
                if ct == "photo" and live_ct == "document":
                    ct = "document"
                    current_content["type"] = "document"
                    doc_fn = getattr(self.bot_instance, "send_document", None)
                    if callable(doc_fn):
                        send_method = doc_fn
                current_content["file_id"] = cached_fid
                send_kwargs[ct] = cached_fid
                out_fast = send_method(**send_kwargs)
            else:
                send_kwargs[ct] = file_source
                out_upload = send_method(**send_kwargs)
                res_up = (await out_upload) if inspect.isawaitable(out_upload) else out_upload
                if res_up:
                    fid, thumb_fid = _extract_msg_file_and_thumb(res_up)
                    if fid and isinstance(fid, str):
                        old_fid_val = current_content.get("original_file_id") or current_content.get("file_id")
                        self.content["file_id"] = fid
                        self.content_for_common["file_id"] = fid
                        current_content["file_id"] = fid
                        await self._record_healed_file_id(
                            old_fid_val,
                            fid,
                            current_content.get("banner_filename"),
                            new_thumb_fid=thumb_fid,
                            promoted_to_doc=promoted_to_doc,
                        )
                return res_up
        return (await out_fast) if inspect.isawaitable(out_fast) else out_fast

    async def _send_collage_preview_singleflight(
        self,
        *,
        current_content: dict,
        doc_fid_hint: str | None,
        prev_fid: str | None,
        prev_bytes: bytes | None,
        prev_kwargs: dict,
        force_rebuild: bool = False,
    ):
        """Serializes the first NSFW collage preview upload so chunked workers reuse preview_file_id."""
        if prev_fid:
            kw = dict(prev_kwargs)
            kw["photo"] = prev_fid
            return await self.bot_instance.send_photo(**kw), prev_fid, prev_bytes
        if not prev_bytes:
            return None, prev_fid, prev_bytes
        async with self._raw_prev_upload_lock:
            latest_pfid, latest_pbytes = await self._prepare_nsfw_collage_preview(
                current_content, doc_fid_hint, force_rebuild=force_rebuild
            )
            if latest_pfid:
                kw = dict(prev_kwargs)
                kw["photo"] = latest_pfid
                out_fast = await self.bot_instance.send_photo(**kw)
                return out_fast, latest_pfid, latest_pbytes
            use_bytes = latest_pbytes or prev_bytes
            if not use_bytes:
                return None, None, None
            kw = dict(prev_kwargs)
            kw["photo"] = BufferedInputFile(use_bytes, filename="collage_preview.jpg")
            res_msg = await self.bot_instance.send_photo(**kw)
            if res_msg is not None:
                new_pfid, _ = _extract_msg_file_and_thumb(res_msg)
                if new_pfid:
                    await self._persist_uploaded_preview_file_id(
                        new_pfid,
                        old_preview_fid=current_content.get("original_preview_fid"),
                    )
                    return res_msg, new_pfid, use_bytes
            return res_msg, None, use_bytes

    async def _prepare_nsfw_collage_preview(
        self,
        current_content: dict,
        doc_fid: str | None,
        force_rebuild: bool = False,
    ) -> tuple[str | None, bytes | None]:
        pfid = (
            current_content.get("preview_file_id")
            or (self.content.get("preview_file_id") if isinstance(self.content, dict) else None)
        )
        if isinstance(pfid, str) and pfid.strip() and not pfid.strip().startswith("<"):
            if pfid in self._healed_media_cache:
                healed_pfid = self._healed_media_cache[pfid]
                if healed_pfid not in self._failed_media_ids:
                    return healed_pfid, None
            if not force_rebuild and pfid not in self._failed_media_ids:
                mirrored = await self._lookup_bot_mirror(pfid)
                if mirrored and mirrored not in self._failed_media_ids:
                    self._healed_media_cache[pfid] = mirrored
                    current_content.setdefault("original_preview_fid", pfid)
                    current_content["preview_file_id"] = mirrored
                    return mirrored, None
                target_bot_id = getattr(self.bot_instance, "id", None)
                try:
                    owner_id = await get_file_owner_id(pfid)
                except Exception:
                    owner_id = None
                if not owner_id or not target_bot_id or int(owner_id) == int(target_bot_id):
                    return pfid, None
                self._failed_media_ids.add(pfid)
                current_content.setdefault("original_preview_fid", pfid)
        async with self._media_heal_lock:
            live_pfid = self.content.get("preview_file_id") if isinstance(self.content, dict) else None
            if isinstance(live_pfid, str) and live_pfid.strip() and not live_pfid.strip().startswith("<"):
                if live_pfid in self._healed_media_cache and self._healed_media_cache[live_pfid] not in self._failed_media_ids:
                    return self._healed_media_cache[live_pfid], None
                if live_pfid not in self._failed_media_ids:
                    mirrored = await self._lookup_bot_mirror(live_pfid)
                    if mirrored and mirrored not in self._failed_media_ids:
                        self._healed_media_cache[live_pfid] = mirrored
                        return mirrored, None
                    target_bot_id = getattr(self.bot_instance, "id", None)
                    try:
                        owner_id = await get_file_owner_id(live_pfid)
                    except Exception:
                        owner_id = None
                    if not owner_id or not target_bot_id or int(owner_id) == int(target_bot_id):
                        return live_pfid, None
                    self._failed_media_ids.add(live_pfid)
                    current_content.setdefault("original_preview_fid", live_pfid)
                    if isinstance(self.content, dict):
                        self.content.setdefault("original_preview_fid", live_pfid)
            cached_bytes = getattr(self, "_cached_collage_preview_bytes", None)
            if not force_rebuild and isinstance(cached_bytes, (bytes, bytearray)) and cached_bytes:
                return None, bytes(cached_bytes)
            pre_prev = current_content.get("preview_bytes") or (
                self.content.get("preview_bytes") if isinstance(self.content, dict) else None
            )
            if not force_rebuild and isinstance(pre_prev, (bytes, bytearray)) and pre_prev:
                self._cached_collage_preview_bytes = bytes(pre_prev)
                return None, self._cached_collage_preview_bytes
            src_bytes = current_content.get("image_bytes") or (self.content.get("image_bytes") if isinstance(self.content, dict) else None)
            if not src_bytes:
                fp = current_content.get("file_path") or (self.content.get("file_path") if isinstance(self.content, dict) else None)
                if isinstance(fp, str) and os.path.isfile(fp):
                    try:
                        def _read_fp_sync(path_str: str) -> bytes:
                            with open(path_str, "rb") as f:
                                return f.read()
                        src_bytes = await asyncio.to_thread(_read_fp_sync, fp)
                    except Exception:
                        src_bytes = None
            if not src_bytes and isinstance(doc_fid, str) and doc_fid.strip() and not doc_fid.strip().startswith("<"):
                src_bytes, _ = await self._download_media_bytes_resilient(doc_fid, banner_filename=current_content.get("filename"))
            if isinstance(src_bytes, (bytes, bytearray)) and src_bytes:
                try:
                    prev_bytes = await asyncio.to_thread(_build_collage_preview_jpeg_sync, bytes(src_bytes))
                    self._cached_collage_preview_bytes = prev_bytes
                    return None, prev_bytes
                except Exception:
                    return None, (bytes(pre_prev) if isinstance(pre_prev, (bytes, bytearray)) and pre_prev else None)
            if isinstance(pre_prev, (bytes, bytearray)) and pre_prev:
                return None, bytes(pre_prev)
            return None, None

    async def _record_healed_file_id(
        self,
        old_fid: str | None,
        new_fid: str,
        banner_filename: str | None = None,
        new_thumb_fid: str | None = None,
        promoted_to_doc: bool = False,
    ) -> None:
        if not new_fid or not isinstance(new_fid, str):
            return
        target_bot_id = getattr(self.bot_instance, "id", None)
        if old_fid and isinstance(old_fid, str) and old_fid != new_fid:
            self._healed_media_cache[old_fid] = new_fid
        try:
            from common.task_manager import spawn_task
            if target_bot_id:
                spawn_task(register_file_owner(new_fid, target_bot_id))
                if old_fid and old_fid != new_fid and not old_fid.startswith("http"):
                    spawn_task(add_file_mirror(old_fid, f"tg_bot_{target_bot_id}", new_fid))
        except Exception:
            pass
        if promoted_to_doc:
            if isinstance(self.content, dict):
                self.content["type"] = "document"
            if isinstance(self.content_for_common, dict):
                self.content_for_common["type"] = "document"
        ct = str(self.content.get("type") or "").split('.')[-1].lower()
        should_persist = (
            not old_fid
            or old_fid in self._failed_media_ids
            or promoted_to_doc
            or _is_ai_content(self.content)
        )
        target_persist_pnum = self.post_num or (
            self.content.get("collage_parent_post")
            if isinstance(self.content, dict) and self.content.get("is_collage")
            else None
        )
        if target_persist_pnum and ct in {"voice", "document", "photo", "video", "animation", "audio"} and should_persist:
            await self._persist_uploaded_single_file_id(new_fid, media_type=ct, new_thumb_fid=new_thumb_fid)
        self._update_banner_cache_after_heal(new_fid, banner_filename)

    async def _prewarm_cross_bot_media(self) -> None:
        """Проактивно проверяет cross-bot file_id до fan-out рассылки и подменяет зеркало или буфер."""
        target_bot_id = getattr(self.bot_instance, "id", None)
        if not target_bot_id:
            return
        ct = str(self.content.get("type") or "").split('.')[-1].lower()
        banner_fname = self.content.get("banner_filename")

        if ct in {"photo", "video", "animation", "document", "audio", "voice", "sticker", "video_note"}:
            fid = self.content.get("file_id")
            if isinstance(fid, str) and fid and not fid.startswith("http") and not fid.strip().startswith("<"):
                mirrored = await self._lookup_bot_mirror(fid)
                if mirrored:
                    self.content["original_file_id"] = fid
                    self.content["file_id"] = mirrored
                    self.content_for_common["original_file_id"] = fid
                    self.content_for_common["file_id"] = mirrored
                    return
                try:
                    owner_id = await get_file_owner_id(fid)
                except Exception:
                    owner_id = None
                if owner_id and int(owner_id) != int(target_bot_id) and not self.content.get("image_bytes") and not self.content.get("voice_bytes"):
                    fb, _ = await self._download_media_bytes_resilient(fid, banner_filename=banner_fname)
                    if fb:
                        self.content["original_file_id"] = fid
                        self.content_for_common["original_file_id"] = fid
                        buf_key = "voice_bytes" if ct == "voice" else "image_bytes"
                        self.content[buf_key] = fb
                        self.content_for_common[buf_key] = fb
                        self.content["file_id"] = None
                        self.content_for_common["file_id"] = None
            if ct == "document" and self.content.get("is_collage"):
                pfid = self.content.get("preview_file_id")
                if isinstance(pfid, str) and pfid and not pfid.startswith("http") and not pfid.strip().startswith("<"):
                    mirrored_prev = await self._lookup_bot_mirror(pfid)
                    if mirrored_prev:
                        self.content["original_preview_fid"] = pfid
                        self.content["preview_file_id"] = mirrored_prev
                        self.content_for_common["original_preview_fid"] = pfid
                        self.content_for_common["preview_file_id"] = mirrored_prev
                    else:
                        try:
                            prev_owner = await get_file_owner_id(pfid)
                        except Exception:
                            prev_owner = None
                        if prev_owner and int(prev_owner) != int(target_bot_id):
                            self.content["original_preview_fid"] = pfid
                            self.content_for_common["original_preview_fid"] = pfid
                            self.content["preview_file_id"] = None
                            self.content_for_common["preview_file_id"] = None
        elif ct == "media_group" and isinstance(self.content.get("media"), list):
            for item in self.content["media"]:
                if not isinstance(item, dict):
                    continue
                fid = item.get("file_id") or item.get("media")
                if not isinstance(fid, str) or not fid or fid.startswith("http") or fid.strip().startswith("<"):
                    continue
                mirrored = await self._lookup_bot_mirror(fid)
                if mirrored:
                    item["original_file_id"] = fid
                    item["file_id"] = mirrored
                    item["media"] = mirrored
                    continue
                try:
                    owner_id = await get_file_owner_id(fid)
                except Exception:
                    owner_id = None
                if owner_id and int(owner_id) != int(target_bot_id):
                    fb, fname = await self._download_media_bytes_resilient(fid)
                    if fb:
                        m_type = str(item.get("type") or "").split('.')[-1].lower() or "photo"
                        ext = "jpg" if m_type == "photo" else ("mp4" if m_type == "video" else ("mp3" if m_type == "audio" else "dat"))
                        buf = BufferedInputFile(fb, filename=fname or f"media.{ext}")
                        item["original_file_id"] = fid
                        item["media"] = buf
                        item["file_id"] = buf


    async def _process_delivery_queue(self, ordered_recipients, start_time):
        queue = deque(ordered_recipients)
        recipient_retry_counts = defaultdict(int)
        CHUNK_SIZE = DELIVERY_INITIAL_CHUNK_SIZE
        phase_budget_sec = _phase_time_budget_sec(self.delivery_phase)
        phase_deadline = start_time + phase_budget_sec if phase_budget_sec else None
        remaining_recipients_for_later = set()
        interrupted_reason = None

        consecutive_success_chunks = 0
        consecutive_timeout_chunks = 0

        _del_target_pnum = self.post_num
        if not _del_target_pnum and isinstance(self.content, dict) and self.content.get("is_collage"):
            try:
                _del_target_pnum = int(self.content.get("collage_parent_post") or 0) or None
            except (TypeError, ValueError):
                _del_target_pnum = None

        while queue:
            if _del_target_pnum and _del_target_pnum in posts_pending_deletion:
                queue.clear()
                remaining_recipients_for_later.clear()
                interrupted_reason = "post_deleted_pending_deletion"
                runtime_logger.info(
                    "delivery_cancelled_post_deleted %s",
                    json.dumps(
                        {
                            "board_id": self.board_id,
                            "post_num": _del_target_pnum,
                            "phase": self.delivery_phase,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
                break

            if shared_state.is_shutting_down or shared_state.drain_shutdown_requested:
                deferred_cnt = len(queue)
                remaining_recipients_for_later.update(queue)
                queue.clear()
                interrupted_reason = "shutdown_drain"
                runtime_logger.info(
                    "delivery_interrupted_by_shutdown %s",
                    json.dumps(
                        {
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "phase": self.delivery_phase,
                            "remaining_recipients": deferred_cnt,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
                break

            if phase_deadline is not None:
                remaining_phase_sec = phase_deadline - time.time()
                if remaining_phase_sec <= DELIVERY_PHASE_GUARD_SEC:
                    remaining_recipients_for_later.update(queue)
                    queue.clear()
                    interrupted_reason = "phase_budget_guard"
                    break

            ct_queue = str(self.content.get("type") or "").split('.')[-1].lower()
            is_album = (ct_queue == "media_group")
            has_raw_media = (
                bool(self.content.get("image_bytes") or self.content.get("voice_bytes")) or
                (is_album and any(
                    isinstance(item, dict) and not isinstance(item.get("media") or item.get("file_id"), str)
                    for item in (self.content.get("media") or [])
                ))
            )
            is_media_post = is_album or has_raw_media or ct_queue in {
                "photo", "video", "animation", "document", "audio", "voice", "sticker", "video_note"
            }
            _has_cached_fid = (
                isinstance(self.content.get("file_id"), str)
                and bool(self.content.get("file_id").strip())
                and not self.content.get("file_id").strip().startswith("<")
                and self.content.get("file_id") not in self._failed_media_ids
            )
            _has_cached_collage_prev = (
                ct_queue == "document"
                and bool(self.content.get("is_collage"))
                and bool(self.content.get("is_nsfw"))
                and isinstance(self.content.get("preview_file_id"), str)
                and bool(self.content.get("preview_file_id").strip())
                and not self.content.get("preview_file_id").strip().startswith("<")
                and self.content.get("preview_file_id") not in self._failed_media_ids
            )
            if (
                (self.stats['success'] > 0 and not has_raw_media)
                or _has_cached_fid
                or _has_cached_collage_prev
                or getattr(self, "_broadcast_media_download_failed", False)
                or getattr(self, "media_group_fallback_to_text", False)
                or getattr(self, "media_url_text_fallback", False)
            ):
                self._media_probe_done = True
            is_heavy_delivery = is_album or has_raw_media
            heavy_timeout_cap = min(45.0, PRIORITY_PHASE_BUDGET_SEC) if PRIORITY_PHASE_BUDGET_SEC > 0 else 45.0
            send_timeout_sec = max(DELIVERY_PER_RECIPIENT_TIMEOUT_SEC, heavy_timeout_cap) if is_heavy_delivery else DELIVERY_PER_RECIPIENT_TIMEOUT_SEC
            should_probe_single = (
                not self._media_probe_done
                and len(queue) > 1
                and (has_raw_media or is_media_post)
            )
            current_chunk_limit = 1 if should_probe_single else CHUNK_SIZE
            chunk = []
            for _ in range(min(len(queue), current_chunk_limit)):
                chunk.append(queue.popleft())

            chunk_start = time.time()
            tasks = [self._send_one_guarded(uid, send_timeout_sec) for uid in chunk]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            chunk_elapsed = time.time() - chunk_start
            flood_wait_seconds = 0
            has_429 = False
            chunk_timeouts = 0

            for uid, res in zip(chunk, results):
                if res == "FATAL_ERROR_STOP":
                    queue.clear()
                    self.stats['errors'] += len(chunk) + len(queue)
                    break
                if isinstance(res, Exception):
                    if isinstance(res, TelegramRetryAfter):
                        has_429 = True
                        wait = res.retry_after
                        recipient_retry_counts[uid] += 1
                        if recipient_retry_counts[uid] <= DELIVERY_MAX_RECIPIENT_RETRIES:
                            flood_wait_seconds = max(flood_wait_seconds, wait)
                            queue.appendleft(uid)
                            self.stats['retries'] += 1
                        else:
                            self.stats['errors'] += 1
                            runtime_logger.warning(
                                "delivery_recipient_retry_exhausted %s",
                                json.dumps(
                                    {
                                        "board_id": self.board_id,
                                        "post_num": self.post_num,
                                        "phase": self.delivery_phase,
                                        "uid": uid,
                                        "retries": recipient_retry_counts[uid],
                                        "reason": "flood_wait",
                                    },
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            )
                    elif isinstance(res, TelegramForbiddenError):
                        self.blocked_users.add(uid)
                        self.stats['blocks'] += 1
                    elif isinstance(res, (TelegramNetworkError, asyncio.TimeoutError, aiohttp.ClientError, ConnectionResetError, OSError)):
                        is_timeout = isinstance(res, asyncio.TimeoutError)
                        if is_timeout:
                            self.stats['timeouts'] += 1
                            chunk_timeouts += 1
                            _record_recent_timeout_uid(uid)
                        retry_limit = min(_MAX_TIMEOUT_RETRIES, DELIVERY_MAX_RECIPIENT_RETRIES) if is_timeout else DELIVERY_MAX_RECIPIENT_RETRIES
                        recipient_retry_counts[uid] += 1
                        if recipient_retry_counts[uid] <= retry_limit:
                            queue.append(uid)
                            self.stats['retries'] += 1
                        else:
                            self.stats['errors'] += 1
                            runtime_logger.warning(
                                "delivery_recipient_retry_exhausted %s",
                                json.dumps(
                                    {
                                        "board_id": self.board_id,
                                        "post_num": self.post_num,
                                        "phase": self.delivery_phase,
                                        "uid": uid,
                                        "retries": recipient_retry_counts[uid],
                                        "retry_limit": retry_limit,
                                        "reason": type(res).__name__,
                                    },
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            )
                    else:
                        self.stats['errors'] += 1
                        runtime_logger.warning(
                            "delivery_recipient_error %s",
                            json.dumps(
                                {
                                    "board_id": self.board_id,
                                    "post_num": self.post_num,
                                    "phase": self.delivery_phase,
                                    "uid": uid,
                                    "error_type": type(res).__name__,
                                    "error_str": str(res)[:300],
                                },
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                        )
                elif res:
                    # For targeted sends (<=10 recipients, e.g. author copy or pinned msg),
                    # keep the full Message object so caller can inspect file_id or message properties.
                    # For mass broadcasts (>10 recipients), store only integer message IDs to save 50-150 MB RAM.
                    if len(self.recipients) <= 10:
                        self.all_results.append((uid, res))
                    else:
                        if isinstance(res, list):
                            _ids = [m.message_id for m in res if hasattr(m, 'message_id')]
                        else:
                            _ids = [res.message_id] if hasattr(res, 'message_id') else []
                        if _ids:
                            self.all_results.append((uid, _ids))

            # Real-time Circuit Breaker:
            # If blocked users exceed anomaly threshold mid-broadcast, trip immediately
            # to protect against foreign bot tokens or widespread Telegram outages.
            active_count = len(self.b_data.get('users', {}).get('active', set()))
            cb_min = max(1, int(os.getenv("BOT_CIRCUIT_BREAKER_MIN_BLOCKS", "200")))
            cb_ratio = max(0.05, float(os.getenv("BOT_CIRCUIT_BREAKER_RATIO", "0.25")))
            cb_threshold = max(cb_min, int(active_count * cb_ratio))
            if len(self.blocked_users) >= cb_threshold:
                runtime_logger.critical(
                    f"🚨 [REAL-TIME CIRCUIT BREAKER] Broadcast on '{self.board_id}' tripped! "
                    f"{len(self.blocked_users)} blocked users exceeded threshold {cb_threshold}. "
                    f"Halting delivery queue immediately to protect subscribers!"
                )
                remaining_recipients_for_later.update(queue)
                queue.clear()
                interrupted_reason = "circuit_breaker_tripped"
                break

            if flood_wait_seconds > 0:
                wait_real = flood_wait_seconds + 1.0
                if phase_deadline is not None and time.time() + wait_real + DELIVERY_PHASE_GUARD_SEC >= phase_deadline:
                    remaining_recipients_for_later.update(queue)
                    queue.clear()
                    interrupted_reason = "phase_budget_before_floodwait"
                    await asyncio.sleep(wait_real)
                    break
                await asyncio.sleep(wait_real)
                consecutive_success_chunks = 0
                consecutive_timeout_chunks = 0
                CHUNK_SIZE = max(DELIVERY_MIN_CHUNK_SIZE, CHUNK_SIZE - 2)
            elif chunk_timeouts > 0:
                # Throttle concurrency and apply bounded backoff on timeouts instead of ramping CHUNK_SIZE up
                consecutive_success_chunks = 0
                consecutive_timeout_chunks += 1
                shrink_step = max(2, min(6, chunk_timeouts))
                CHUNK_SIZE = max(DELIVERY_MIN_CHUNK_SIZE, CHUNK_SIZE - shrink_step)
                timeout_backoff = min(2.5, 0.35 * min(consecutive_timeout_chunks, 6))
                if phase_deadline is not None:
                    remaining_for_sleep = (phase_deadline - time.time()) - DELIVERY_PHASE_GUARD_SEC
                    if remaining_for_sleep <= 0.1:
                        remaining_recipients_for_later.update(queue)
                        queue.clear()
                        interrupted_reason = "phase_budget_before_timeout_backoff"
                        break
                    timeout_backoff = min(timeout_backoff, remaining_for_sleep)
                if timeout_backoff > 0.01:
                    await asyncio.sleep(timeout_backoff)
            else:
                consecutive_timeout_chunks = 0
                # Calibrated pacing targeting 28.0 msg/sec safe ceiling per bot token
                target_duration = len(chunk) / 28.0
                remaining_pace_sleep = max(0.0, target_duration - chunk_elapsed)
                if remaining_pace_sleep > 0.001:
                    await asyncio.sleep(remaining_pace_sleep)
                else:
                    await asyncio.sleep(0)
                if has_429:
                    consecutive_success_chunks = 0
                    CHUNK_SIZE = max(DELIVERY_MIN_CHUNK_SIZE, CHUNK_SIZE - 2)
                else:
                    consecutive_success_chunks += 1
                    if consecutive_success_chunks >= 3 and CHUNK_SIZE < DELIVERY_MAX_CHUNK_SIZE:
                        CHUNK_SIZE = min(DELIVERY_MAX_CHUNK_SIZE, CHUNK_SIZE + 1)
                        consecutive_success_chunks = 0

        return remaining_recipients_for_later, interrupted_reason, phase_budget_sec

    def _log_delivery_metrics(
        self,
        active_recipients,
        original_recipients_count,
        start_time,
        remaining_recipients_for_later,
        interrupted_reason,
        phase_budget_sec
    ):
        time_taken = time.time() - start_time
        post_created_at = self.post_data_copy.get("timestamp") if self.post_data_copy else None
        post_age_sec = None
        if isinstance(post_created_at, datetime):
            post_age_sec = max(0.0, time.time() - post_created_at.timestamp())
        elif isinstance(post_created_at, (int, float)):
            post_age_sec = max(0.0, time.time() - float(post_created_at))
        queue_total_sec = None
        if self.queue_enqueued_at is not None:
            try:
                queue_total_sec = max(0.0, time.time() - float(self.queue_enqueued_at))
            except (TypeError, ValueError):
                queue_total_sec = None

        delivery_record = {
            "ts": round(time.time(), 3),
            "board_id": self.board_id,
            "post_num": self.post_num,
            "phase": self.delivery_phase,
            "type": str(self.content.get("type")),
            "recipients": len(active_recipients),
            "phase_recipients": len(active_recipients),
            "original_recipients": original_recipients_count,
            "deferred_recipients": self.delivery_deferred_recipients,
            "priority_recipients": self.stats["priority_recipients"],
            "passive_recipients": self.stats["passive_recipients"],
            "success": self.stats["success"],
            "blocks": self.stats["blocks"],
            "errors": self.stats["errors"],
            "ghosts": self.stats["ghosts"],
            "retries": self.stats["retries"],
            "timeouts": self.stats["timeouts"],
            "budget_deferred": len(remaining_recipients_for_later),
            "interrupted_reason": interrupted_reason,
            "phase_budget_sec": phase_budget_sec,
            "seconds": round(time_taken, 3),
            "post_age_sec": round(post_age_sec, 3) if post_age_sec is not None else None,
            "queue_wait_sec": round(self.queue_wait_sec, 3) if self.queue_wait_sec is not None else None,
            "queue_total_sec": round(queue_total_sec, 3) if queue_total_sec is not None else None,
        }
        metrics_dict = getattr(main, "delivery_metrics", None)
        if metrics_dict is not None and self.board_id in metrics_dict:
            metrics_dict[self.board_id].append(delivery_record)
        if self.stats["timeouts"] > 0:
            runtime_logger.info(
                "delivery_result %s",
                json.dumps(delivery_record, ensure_ascii=False, separators=(",", ":")),
            )
        else:
            runtime_logger.debug(
                "delivery_result %s",
                json.dumps(delivery_record, ensure_ascii=False, separators=(",", ":")),
            )
        if time_taken >= DELIVERY_SLOW_PHASE_SEC or (queue_total_sec is not None and queue_total_sec >= DELIVERY_SLOW_PHASE_SEC):
            runtime_logger.debug(
                "delivery_slow %s",
                json.dumps(delivery_record, ensure_ascii=False, separators=(",", ":")),
            )
        if remaining_recipients_for_later:
            runtime_logger.debug(
                "delivery_phase_budget_deferred %s",
                json.dumps(delivery_record, ensure_ascii=False, separators=(",", ":")),
            )


    async def _save_copies_to_db(self, keep_volatile_bytes: bool = False, keep_preview_bytes: bool = False):
        parent_collage_pnum = 0
        if not self.post_num and isinstance(self.content, dict) and self.content.get("is_collage"):
            try:
                parent_collage_pnum = int(self.content.get("collage_parent_post") or 0)
            except (TypeError, ValueError):
                parent_collage_pnum = 0
        is_attached_collage = bool(not self.post_num and parent_collage_pnum > 0)
        copy_post_num = int(self.post_num or parent_collage_pnum or 0)
        if copy_post_num > 0 and copy_post_num not in posts_pending_deletion and not self.content.get('is_shadow_reject'):
            copies_for_db = []
            trimmed_copy_posts = 0
            trimmed_copy_refs = 0
            trimmed_msg_storage = 0
            async with storage_lock:
                keep_copy_maps_in_ram = copy_post_num in messages_storage and MAX_COPY_MAP_POSTS_IN_MEMORY > 0
                for uid, item in self.all_results:
                    items = item if isinstance(item, list) else [item]
                    msg_ids = [m.message_id if hasattr(m, 'message_id') else int(m) for m in items if m is not None]
                    if msg_ids:
                        for mid in msg_ids:
                            copies_for_db.append((uid, mid))
                        if keep_copy_maps_in_ram:
                            if is_attached_collage:
                                c_map = collage_to_messages.setdefault(copy_post_num, {})
                                c_map[uid] = msg_ids[0] if len(msg_ids) == 1 else msg_ids
                            else:
                                post_to_messages.setdefault(copy_post_num, {})[uid] = msg_ids[0] if len(msg_ids) == 1 else msg_ids
                            for mid in msg_ids:
                                message_to_post[(uid, mid)] = copy_post_num
                if keep_copy_maps_in_ram and MAX_COPY_MAP_POSTS_IN_MEMORY > 0:
                    trimmed_copy_posts, trimmed_copy_refs = _trim_post_copy_maps_unlocked(MAX_COPY_MAP_POSTS_IN_MEMORY)
                if MAX_MESSAGES_IN_MEMORY > 0:
                    trimmed_msg_storage = _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)
            if trimmed_copy_posts or trimmed_msg_storage:
                runtime_logger.debug(
                    "ram_trim %s",
                    json.dumps(
                        {
                            "copy_posts_rm": trimmed_copy_posts,
                            "copy_refs_rm": trimmed_copy_refs,
                            "copy_limit": MAX_COPY_MAP_POSTS_IN_MEMORY,
                            "msg_storage_rm": trimmed_msg_storage,
                            "msg_limit": MAX_MESSAGES_IN_MEMORY,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            if copies_for_db:
                try:
                    if is_attached_collage:
                        await add_collage_copies(copy_post_num, copies_for_db)
                    else:
                        await add_post_copies(copy_post_num, copies_for_db)
                except Exception as e:
                    if "FOREIGN KEY constraint failed" in str(e):
                        pass
                    else:
                        print(f"⚠️ Ошибка сохранения копий для #{copy_post_num}: {e}")

        # Free temporary media buffers once upload succeeded or no recipients remain.
        # If an NSFW HD collage was only delivered via blurred preview_file_id (no document file_id yet),
        # preserve one spooled copy on disk for dl_collage:{post_num} / later /nsfw off recipients.
        target_spool_pnum = 0
        try:
            target_spool_pnum = int(
                self.post_num
                or (self.content.get("collage_parent_post") if isinstance(self.content, dict) else 0)
                or 0
            )
        except (TypeError, ValueError):
            target_spool_pnum = 0
        raw_fid_saved = self.content.get("file_id") if isinstance(self.content, dict) else None
        has_doc_fid_saved = (
            isinstance(raw_fid_saved, str)
            and bool(raw_fid_saved.strip())
            and not raw_fid_saved.strip().startswith("<")
        )
        raw_collage_bytes = (
            (self.content.get("image_bytes") if isinstance(self.content, dict) else None)
            or getattr(self, "_broadcast_downloaded_fb", None)
        )
        if (
            not keep_volatile_bytes
            and target_spool_pnum > 0
            and not has_doc_fid_saved
            and isinstance(self.content, dict)
            and self.content.get("is_collage")
            and self.content.get("is_nsfw")
            and isinstance(raw_collage_bytes, (bytes, bytearray))
            and raw_collage_bytes
        ):
            try:
                c_ext = os.path.splitext(str(self.content.get("filename") or "collage.png"))[1].lstrip(".").lower()
                if not c_ext or not c_ext.isalnum() or len(c_ext) > 5:
                    c_ext = "jpg" if bytes(raw_collage_bytes)[:3] == b"\xff\xd8\xff" else "png"
                spool_dir = os.path.join("data", "delivery_media")
                spool_path = os.path.join(spool_dir, f"collage_{target_spool_pnum}.{c_ext}")
                def _write_collage_spool_sync(d: str, p: str, payload: bytes) -> None:
                    os.makedirs(d, exist_ok=True)
                    with open(p, "wb") as f_sp:
                        f_sp.write(payload)
                await asyncio.to_thread(_write_collage_spool_sync, spool_dir, spool_path, bytes(raw_collage_bytes))
                self.content["file_path"] = spool_path
                if isinstance(self.content_for_common, dict):
                    self.content_for_common["file_path"] = spool_path
            except Exception as sp_err:
                runtime_logger.warning("collage_spool_preserve_failed post=%s err=%s", target_spool_pnum, sp_err)
        self._broadcast_downloaded_fb = None
        if not keep_volatile_bytes:
            if hasattr(self, 'content') and isinstance(self.content, dict):
                self.content.pop("image_bytes", None)
                if not keep_preview_bytes:
                    self.content.pop("preview_bytes", None)
                self.content.pop("voice_bytes", None)
            if hasattr(self, 'content_for_common') and isinstance(self.content_for_common, dict):
                self.content_for_common.pop("image_bytes", None)
                if not keep_preview_bytes:
                    self.content_for_common.pop("preview_bytes", None)
                self.content_for_common.pop("voice_bytes", None)

    async def _remove_blocked_users(self):
        if not self.blocked_users:
            return

        # CIRCUIT BREAKER & SAFETY GUARDS:
        # 1. Bot identity check: verify this board has its own dedicated token and this bot matches it.
        # Never fall back to /b/'s token — otherwise a foreign /b/ bot broadcast could purge tokenless boards like /biz/.
        from common.board_config import BOARD_CONFIG
        raw_board_token = BOARD_CONFIG.get(self.board_id, {}).get("token")
        board_token = raw_board_token.strip() if isinstance(raw_board_token, str) else ""
        current_token = getattr(self.bot_instance, "token", None)
        if not board_token:
            runtime_logger.warning(
                f"🚨 [CIRCUIT BREAKER] Suppressed user removal on '{self.board_id}': "
                f"board has no dedicated bot token configured. No users will be removed!"
            )
            return
        if not isinstance(current_token, str) or not current_token.strip() or current_token.strip() != board_token:
            runtime_logger.critical(
                f"🚨 [CIRCUIT BREAKER] Suppressed user removal on '{self.board_id}': "
                f"bot token mismatch (broadcast used foreign or tokenless bot). No users will be removed!"
            )
            return

        # 2. Anomaly limit: If more than 25 users or > 10% of active users are flagged as blocked in a single broadcast,
        # it is almost certainly a Telegram API outage or network anomaly, NOT a genuine mass block.
        active_count = len(self.b_data.get('users', {}).get('active', set()))
        threshold = max(25, int(active_count * 0.10))
        if len(self.blocked_users) > threshold:
            runtime_logger.critical(
                f"🚨 [CIRCUIT BREAKER] Suppressed mass removal of {len(self.blocked_users)} users on '{self.board_id}' "
                f"(threshold: {threshold}, active: {active_count}). Potential network/token issue!"
            )
            return

        users_to_remove_db = []
        for uid in self.blocked_users:
            if uid in self.b_data['users']['active']:
                self.b_data['users']['active'].discard(uid)
                users_to_remove_db.append(uid)

        purge_fn = getattr(main, "purge_users_from_board_ram", None)
        freed = await purge_fn(self.board_id, users_to_remove_db) if purge_fn else 0

        if users_to_remove_db:
            from common.database import deactivate_users_from_board_batch
            await deactivate_users_from_board_batch(users_to_remove_db, self.board_id)
            try:
                from block_rain_engine import schedule_block_rain_for_users
                schedule_block_rain_for_users(
                    list(users_to_remove_db),
                    self.board_id,
                    bot_instance=self.bot_instance,
                )
            except Exception as rain_err:
                runtime_logger.debug(
                    f"[{self.board_id}] Block rain scheduling skipped: {rain_err}"
                )

        # Очистка PostCopies в SQLite и маппингов post_to_messages/message_to_post
        await remove_blocked_user_copies(self.blocked_users)

        if freed > 0:
            runtime_logger.debug(
                f"🚫 [{self.board_id}] Удалено {len(self.blocked_users)} заблокировавших пользователей. Освобождено RAM: {freed}."
            )

    async def _send_one_guarded(self, uid: int, timeout_sec: float = DELIVERY_PER_RECIPIENT_TIMEOUT_SEC):
        is_album = (self.content.get("type") == "media_group")
        has_raw_media = (
            bool(self.content.get("image_bytes") or self.content.get("voice_bytes")) or
            (is_album and any(
                isinstance(item, dict) and not isinstance(item.get("media") or item.get("file_id"), str)
                for item in (self.content.get("media") or [])
            ))
        )
        is_heavy_delivery = is_album or has_raw_media
        if is_heavy_delivery:
            request_timeout_sec = int(max(DELIVERY_TELEGRAM_REQUEST_TIMEOUT_SEC, timeout_sec))
        else:
            request_timeout_sec = int(min(DELIVERY_TELEGRAM_REQUEST_TIMEOUT_SEC, timeout_sec))
        try:
            return await asyncio.wait_for(
                self._send_one(uid, request_timeout_sec),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError as exc:
            _record_recent_timeout_uid(uid)
            runtime_logger.warning(
                "delivery_recipient_timeout %s",
                json.dumps(
                    {
                        "board_id": self.board_id,
                        "post_num": self.post_num,
                        "phase": self.delivery_phase,
                        "uid": uid,
                        "timeout_sec": timeout_sec,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
            return exc

    async def _send_one(self, uid: int, telegram_request_timeout_sec: int):
        request_timeout = max(3, int(telegram_request_timeout_sec))
        u_set = self.users_settings.get(uid, {'nsfw': False, 'hide': set()})
        if (u_set.get('disable_ai_roasts') or u_set.get('hide_ai_slop')) and self.is_ai_content:
            return None
        user_hide = u_set.get('hide')
        if user_hide:
            check_text = self.hide_check_text
            if any(str(word).strip().lower() in check_text for word in user_hide if str(word).strip()):
                lang_local = 'en' if self.board_id == 'int' else 'ru'
                placeholder = "🛡 Message hidden" if lang_local == 'en' else "🛡 Сообщение скрыто"
                try:
                    hide_text = f"{self.base_head_html}\n{placeholder}" if self.base_head_html else placeholder
                    res = await self.bot_instance.send_message(
                        uid,
                        hide_text,
                        parse_mode="HTML",
                        request_timeout=request_timeout,
                    )
                    self.stats['success'] += 1
                    return res
                except TelegramForbiddenError:
                    self.blocked_users.add(uid)
                    self.stats['blocks'] += 1
                    return None
                except TelegramRetryAfter:
                    raise
                except TelegramBadRequest:
                    self.stats['errors'] += 1
                    return None
                except Exception as e:
                    runtime_logger.warning(f"Hide check send error for {uid}: {e}")
                    self.stats['errors'] += 1
                    return None

        is_direct_reply = bool(
            self.reply_to_post_author_id is not None
            and self.reply_to_post_author_id > 0
            and uid > 0
            and uid == self.reply_to_post_author_id
        )
        head = self.highlight_head_html if is_direct_reply else self.base_head_html
        body = self.common_formatted_body
        send_content = self.content_for_common
        if u_set.get('lie_media'):
            try:
                send_content = await _build_lie_media_content(self.content_for_common, self.board_id)
                if send_content is not self.content_for_common:
                    body = await _format_message_body(
                        content=send_content,
                        user_id_for_context=uid,
                        post_data=self.post_data_copy,
                        reply_to_post_author_id=self.reply_to_post_author_id,
                        quote_info=send_content.get('quote_info')
                    )
            except Exception as exc:
                runtime_logger.warning(
                    "lie_media_replacement_failed %s",
                    json.dumps(
                        {
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "uid": uid,
                            "error": type(exc).__name__,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
                send_content = self.content_for_common
        current_content = send_content

        if self.mentioned_authors and not (
            _is_ai_voice_content(send_content) and send_content.get('reply_to_post')
        ):
            text_with_you = add_you_to_my_posts_fast(self.raw_text, uid, self.mentioned_authors)
            if text_with_you != self.raw_text:
                current_content = send_content.copy()
                target_field = 'text' if 'text' in current_content else 'caption'
                current_content[target_field] = text_with_you
                body = await _format_message_body(
                    content=current_content,
                    user_id_for_context=uid,
                    post_data=self.post_data_copy,
                    reply_to_post_author_id=self.reply_to_post_author_id,
                    quote_info=current_content.get('quote_info')
                )
        elif is_direct_reply:
             body = await _format_message_body(
                content=current_content,
                user_id_for_context=uid,
                post_data=self.post_data_copy,
                reply_to_post_author_id=self.reply_to_post_author_id,
                quote_info=current_content.get('quote_info')
            )

        full_text = f"{head}\n\n{body}" if (head and body) else (head or body)
        def _pick_anchor_mid(raw_val):
            if isinstance(raw_val, (list, tuple)):
                valid = [int(x) for x in raw_val if x is not None and not isinstance(x, bool) and str(x).isdecimal() and int(x) > 0]
                return min(valid) if valid else None
            if isinstance(raw_val, int) and not isinstance(raw_val, bool) and raw_val > 0:
                return raw_val
            if isinstance(raw_val, str) and raw_val.isdecimal() and int(raw_val) > 0:
                return int(raw_val)
            return None

        reply_to_mid = None
        if self.reply_info:
            reply_to_mid = _pick_anchor_mid(self.reply_info.get(uid))

        if reply_to_mid is None and self.post_num_for_replies:
            async with storage_lock:
                replies_map = post_to_messages.get(self.post_num_for_replies)
                if replies_map:
                    reply_to_mid = _pick_anchor_mid(replies_map.get(uid))

        if reply_to_mid is None and self.post_num_for_replies:
            reply_to_mid = _pick_anchor_mid(self.db_replies_map.get(uid))

        is_sage = send_content.get('is_sage', False)
        has_spoiler = bool(u_set.get('nsfw'))
        max_attempts = 5

        def _telegram_parse_error(err_low: str) -> bool:
            return (
                "can't parse entities" in err_low
                or "can't find end tag" in err_low
                or "unsupported start tag" in err_low
                or "unmatched end tag" in err_low
                or "can't parse message text" in err_low
            )

        def _plain_delivery_text() -> str:
            plain_head = html.unescape(clean_html_tags(head or ""))
            plain_body = html.unescape(clean_html_tags(body or ""))
            if plain_head and plain_body:
                text = f"{plain_head}\n\n{plain_body}"
            else:
                text = plain_head or plain_body
            return text.strip()

        def _log_plain_fallback(reason: str) -> None:
            if self.html_plain_fallback_logged:
                return
            runtime_logger.warning(
                "delivery_html_plain_fallback %s",
                json.dumps(
                    {
                        "board_id": self.board_id,
                        "post_num": self.post_num,
                        "phase": self.delivery_phase,
                        "type": str(current_content.get("type")),
                        "reason": reason,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
            self.html_plain_fallback_logged = True

        async def _send_plain_text_parts(
            reason: str,
            text: str | None = None,
            reply_to_id: int | None = None,
            include_keyboard: bool = True,
        ):
            _log_plain_fallback(reason)
            sent_msgs = []
            raw_text = text if (text is not None and text.strip()) else _plain_delivery_text()
            fallback_text = raw_text.strip() or "📎 [Сообщение]"
            raw_parts = split_text(fallback_text, 4096)
            parts = [p for p in raw_parts if p.strip()] or [fallback_text]
            target_reply_id = reply_to_id if reply_to_id is not None else reply_to_mid
            for i, part in enumerate(parts):
                try:
                    m = await self.bot_instance.send_message(
                        chat_id=uid,
                        text=part,
                        reply_to_message_id=target_reply_id if i == 0 else None,
                        reply_markup=self.final_keyboard if include_keyboard and i == len(parts) - 1 else None,
                        disable_notification=is_sage,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        request_timeout=request_timeout,
                    )
                except TelegramBadRequest as tb_err:
                    err_low = tb_err.message.lower()
                    if (
                        "user_is_blocked" in err_low
                        or "chat not found" in err_low
                        or "user not found" in err_low
                        or "bot was blocked by the user" in err_low
                        or "user is deactivated" in err_low
                    ):
                        self.blocked_users.add(uid)
                        raise TelegramForbiddenError(method=tb_err.method, message=tb_err.message)
                    if "flood control" in err_low or "retry after" in err_low:
                        wait_sec = int(re.search(r'\d+', tb_err.message).group()) if re.search(r'\d+', tb_err.message) else 15
                        raise TelegramRetryAfter(method=tb_err.method, message=tb_err.message, retry_after=wait_sec)
                    if "message to be replied not found" in err_low and target_reply_id:
                        target_reply_id = None
                        m = await self.bot_instance.send_message(
                            chat_id=uid,
                            text=part,
                            reply_to_message_id=None,
                            reply_markup=self.final_keyboard if include_keyboard and i == len(parts) - 1 else None,
                            disable_notification=is_sage,
                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                            request_timeout=request_timeout,
                        )
                    else:
                        runtime_logger.warning("plain_text_fallback_failed for user %s: %s", uid, tb_err)
                        self.stats['errors'] += 1
                        return None
                sent_msgs.append(m)
            self.stats['success'] += 1
            return sent_msgs

        def _get_thread_or_board_link() -> str:
            from common.config import SITE_PUBLIC_BASE_URL
            board = self.board_id or "b"
            thread_id = None
            if self.post_data_copy:
                thread_id = self.post_data_copy.get('thread_id')
            if not thread_id and isinstance(self.content, dict):
                thread_id = self.content.get('thread_id')
            if not thread_id and self.post_num:
                thread_id = messages_storage.get(self.post_num, {}).get('thread_id')

            base_url = (SITE_PUBLIC_BASE_URL or "https://tgach.top").rstrip('/')
            if thread_id:
                link = f"{base_url}/{board}/res/{thread_id}.html"
                if self.post_num:
                    link += f"#{self.post_num}"
            else:
                link = f"{base_url}/{board}/"
                if self.post_num:
                    link += f"#{self.post_num}"
            return link

        async def _send_media_group_text_link_fallback(reason: str):
            plain_text = _plain_delivery_text()
            ref_link = _get_thread_or_board_link()
            link_line = f"🔗 {ref_link}"
            final_text = f"{plain_text}\n\n{link_line}" if plain_text else link_line
            runtime_logger.warning(
                "delivery_media_group_invalid_dimensions_fallback %s",
                json.dumps(
                    {
                        "board_id": self.board_id,
                        "post_num": self.post_num,
                        "phase": self.delivery_phase,
                        "uid": uid,
                        "reason": reason,
                        "ref_link": ref_link,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
            return await _send_plain_text_parts(reason, text=final_text)

        async def _send_text_fallback(reason: str):
            ct = str(current_content.get("type") or "").split('.')[-1].lower()
            is_voice_fallback = (
                reason in ("voice_messages_forbidden", "voices_forbidden", "voice_messages_restricted")
                or ct == "voice"
            )
            is_video_note_fallback = (
                reason in ("video_notes_forbidden", "video_note_forbidden", "video_notes_restricted", "can't send video note")
                or ct == "video_note"
            )
            is_sticker_fallback = (
                reason in ("stickers_forbidden", "sticker_forbidden", "can't send sticker", "can't send stickers")
                or ct == "sticker"
            )

            head_part = (head or self.base_head_html or "").strip()
            has_head = bool(clean_html_tags(head_part).strip())

            if is_voice_fallback:
                # Extract transcription from all available layers
                transcription = (
                    current_content.get("transcription")
                    or current_content.get("roast_text")
                    or current_content.get("voice_text")
                    or current_content.get("text")
                    or current_content.get("caption")
                    or (self.content.get("transcription") if isinstance(self.content, dict) else None)
                    or (self.content.get("roast_text") if isinstance(self.content, dict) else None)
                    or (self.content_for_common.get("transcription") if isinstance(self.content_for_common, dict) else None)
                    or (self.content_for_common.get("roast_text") if isinstance(self.content_for_common, dict) else None)
                    or (self.post_data_copy.get('content', {}).get('transcription') if self.post_data_copy else None)
                    or (self.post_data_copy.get('content', {}).get('roast_text') if self.post_data_copy else None)
                )
                if not transcription and current_content.get("file_id"):
                    try:
                        from common.db_pool import get_pool
                        pool = await get_pool()
                        cur_vt = await pool.execute(
                            "SELECT transcription FROM VoiceTranscriptions WHERE file_id = ? LIMIT 1",
                            (current_content["file_id"],)
                        )
                        row_vt = await cur_vt.fetchone()
                        if row_vt and row_vt[0]:
                            transcription = row_vt[0]
                    except Exception:
                        pass

                ref_link = _get_thread_or_board_link()
                voice_body_parts = []
                if transcription:
                    t_str = convert_site_tags_to_telegram(str(transcription).strip())
                    voice_body_parts.append(f"🎤 <b>[Голосовое сообщение]</b>:\n{t_str}")
                else:
                    voice_body_parts.append("🎤 <i>[Голосовое сообщение]</i>")

                if ref_link and reason in ("voice_messages_forbidden", "voices_forbidden", "voice_messages_restricted"):
                    voice_body_parts.append(f"🔗 <a href=\"{ref_link}\">{ref_link}</a>")

                voice_body = "\n\n".join(voice_body_parts)
                fallback_text = f"{head_part}\n\n{voice_body}" if has_head else voice_body

                runtime_logger.info(
                    "delivery_voice_text_fallback %s",
                    json.dumps(
                        {
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "phase": self.delivery_phase,
                            "uid": uid,
                            "reason": reason,
                            "has_transcription": bool(transcription),
                            "ref_link": ref_link,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            elif is_video_note_fallback:
                ref_link = _get_thread_or_board_link()
                note_body_parts = ["📹 <b>[Видеосообщение]</b>"]
                note_text = (
                    current_content.get("text")
                    or current_content.get("caption")
                    or (self.content.get("text") if isinstance(self.content, dict) else None)
                    or (self.content.get("caption") if isinstance(self.content, dict) else None)
                )
                if note_text:
                    t_str = convert_site_tags_to_telegram(str(note_text).strip())
                    note_body_parts.append(t_str)
                if ref_link:
                    note_body_parts.append(f"🔗 <a href=\"{ref_link}\">{ref_link}</a>")

                note_body = "\n\n".join(note_body_parts)
                fallback_text = f"{head_part}\n\n{note_body}" if has_head else note_body

                runtime_logger.info(
                    "delivery_video_note_text_fallback %s",
                    json.dumps(
                        {
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "phase": self.delivery_phase,
                            "uid": uid,
                            "reason": reason,
                            "ref_link": ref_link,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            elif is_sticker_fallback:
                ref_link = _get_thread_or_board_link()
                st_emoji = (
                    current_content.get("emoji")
                    or (current_content.get("sticker", {}).get("emoji") if isinstance(current_content.get("sticker"), dict) else None)
                    or ""
                )
                emoji_label = f" {st_emoji}" if st_emoji else ""
                sticker_body_parts = [f"🎭 <b>[Стикер{emoji_label}]</b>"]
                if ref_link:
                    sticker_body_parts.append(f"🔗 <a href=\"{ref_link}\">{ref_link}</a>")

                sticker_body = "\n\n".join(sticker_body_parts)
                fallback_text = f"{head_part}\n\n{sticker_body}" if has_head else sticker_body

                runtime_logger.info(
                    "delivery_sticker_text_fallback %s",
                    json.dumps(
                        {
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "phase": self.delivery_phase,
                            "uid": uid,
                            "reason": reason,
                            "emoji": st_emoji,
                            "ref_link": ref_link,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            else:
                body_candidate = (full_text or "").strip()
                media_url = current_content.get("image_url")
                ref_link = _get_thread_or_board_link()

                if not clean_html_tags(body_candidate).strip():
                    media_labels = {
                        'photo': '🖼 [Изображение]',
                        'video': '🎬 [Видео]',
                        'animation': '🎞 [GIF]',
                        'document': '📄 [Документ]',
                        'audio': '🎵 [Аудиозапись]',
                    }
                    label = media_labels.get(ct, '📎 [Вложение]')
                    media_body_parts = [f"<b>{label}</b>"]
                    if media_url:
                        media_body_parts.append(f"🔗 <a href=\"{escape_html(str(media_url))}\">{escape_html(str(media_url))}</a>")
                    elif ref_link:
                        media_body_parts.append(f"🔗 <a href=\"{ref_link}\">{ref_link}</a>")
                    media_body = "\n\n".join(media_body_parts)
                    fallback_text = f"{head_part}\n\n{media_body}" if has_head else media_body
                else:
                    fallback_text = body_candidate
                    if media_url and str(media_url) not in fallback_text:
                        fallback_text = f"{fallback_text}\n\n{escape_html(str(media_url))}"

                if not self.media_url_fallback_logged:
                    runtime_logger.warning(
                        "delivery_media_url_text_fallback %s",
                        json.dumps(
                            {
                                "board_id": self.board_id,
                                "post_num": self.post_num,
                                "phase": self.delivery_phase,
                                "type": str(current_content.get("type")),
                                "reason": reason,
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    )
                    self.media_url_fallback_logged = True

            raw_parts = split_text(fallback_text, 4096)
            parts = [p for p in raw_parts if clean_html_tags(p).strip()]
            if not parts:
                safe_clean = clean_html_tags(fallback_text).strip()
                parts = [fallback_text if safe_clean else "📎 [Сообщение]"]

            sent_msgs = []
            cur_reply_id = reply_to_mid
            for i, part in enumerate(parts):
                try:
                    m = await self.bot_instance.send_message(
                        chat_id=uid,
                        text=part,
                        parse_mode="HTML",
                        reply_to_message_id=cur_reply_id if i == 0 else None,
                        reply_markup=self.final_keyboard if i == len(parts) - 1 else None,
                        disable_notification=is_sage,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        request_timeout=request_timeout,
                    )
                except TelegramBadRequest as tb_err:
                    err_low = tb_err.message.lower()
                    if (
                        "user_is_blocked" in err_low
                        or "chat not found" in err_low
                        or "user not found" in err_low
                        or "bot was blocked by the user" in err_low
                        or "user is deactivated" in err_low
                    ):
                        self.blocked_users.add(uid)
                        raise TelegramForbiddenError(method=tb_err.method, message=tb_err.message)
                    if "flood control" in err_low or "retry after" in err_low:
                        wait_sec = int(re.search(r'\d+', tb_err.message).group()) if re.search(r'\d+', tb_err.message) else 15
                        raise TelegramRetryAfter(method=tb_err.method, message=tb_err.message, retry_after=wait_sec)
                    if "message to be replied not found" in err_low and cur_reply_id:
                        cur_reply_id = None
                        m = await self.bot_instance.send_message(
                            chat_id=uid,
                            text=part,
                            parse_mode="HTML",
                            reply_to_message_id=None,
                            reply_markup=self.final_keyboard if i == len(parts) - 1 else None,
                            disable_notification=is_sage,
                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                            request_timeout=request_timeout,
                        )
                    elif _telegram_parse_error(err_low):
                        return await _send_plain_text_parts("text_fallback_parse_error", _plain_delivery_text(), reply_to_id=cur_reply_id)
                    elif "message text is empty" in err_low or "text is empty" in err_low:
                        plain_safe = clean_html_tags(part).strip() or "📎 [Сообщение]"
                        m = await self.bot_instance.send_message(
                            chat_id=uid,
                            text=plain_safe,
                            reply_to_message_id=cur_reply_id if i == 0 else None,
                            reply_markup=self.final_keyboard if i == len(parts) - 1 else None,
                            disable_notification=is_sage,
                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                            request_timeout=request_timeout,
                        )
                    else:
                        runtime_logger.warning("text_fallback_unknown_bad_request for user %s: %s", uid, tb_err)
                        return await _send_plain_text_parts("text_fallback_unknown_bad_request", reply_to_id=cur_reply_id)
                sent_msgs.append(m)
            self.stats['success'] += 1
            return sent_msgs

        def _plain_media_source(media_type: str):
            if current_content.get("voice_bytes"):
                return BufferedInputFile(current_content["voice_bytes"], filename="roast.ogg")
            fb = getattr(self, '_broadcast_downloaded_fb', None) or current_content.get("image_bytes")
            if fb:
                extensions = {'photo': 'jpg', 'animation': 'gif', 'audio': 'mp3', 'voice': 'ogg', 'document': 'png'}
                fname_hint = current_content.get("filename") or current_content.get("banner_filename")
                fname_out = fname_hint if (isinstance(fname_hint, str) and fname_hint.strip()) else f"file.{extensions.get(media_type, 'mp4')}"
                return BufferedInputFile(fb, filename=fname_out)
            src = current_content.get("file_id") or current_content.get("image_url")
            if isinstance(src, str) and (src.strip().startswith('<') or not src.strip()):
                return None
            return src

        async def _send_plain_media_fallback(reason: str):
            plain_text = _plain_delivery_text()
            ct = str(current_content.get("type") or "").split('.')[-1].lower()
            if ct == "text" or reason == "bad_file_id":
                return await _send_plain_text_parts(reason, plain_text)
            if ct == 'document' and has_spoiler and current_content.get("is_nsfw") and current_content.get("is_collage"):
                doc_fid = current_content.get("file_id") if (isinstance(current_content.get("file_id"), str) and not current_content.get("file_id").strip().startswith('<')) else None
                kb = self._build_collage_download_keyboard()
                prev_fid, prev_bytes = await self._prepare_nsfw_collage_preview(current_content, doc_fid)
                res_p = None
                prev_reply_to_mid = reply_to_mid
                for attempt_idx in range(2):
                    if not (prev_fid or prev_bytes):
                        break
                    kwargs = {
                        'chat_id': uid,
                        'has_spoiler': True,
                        'reply_to_message_id': prev_reply_to_mid,
                        'reply_markup': kb,
                        'disable_notification': is_sage,
                        'request_timeout': request_timeout,
                    }
                    if plain_text and get_telegram_utf16_len(plain_text) <= 1024:
                        kwargs['caption'] = plain_text
                    try:
                        res_p, prev_fid, prev_bytes = await self._send_collage_preview_singleflight(
                            current_content=current_content,
                            doc_fid_hint=doc_fid,
                            prev_fid=prev_fid,
                            prev_bytes=prev_bytes,
                            prev_kwargs=kwargs,
                            force_rebuild=(attempt_idx > 0),
                        )
                        break
                    except TelegramForbiddenError:
                        self.blocked_users.add(uid)
                        raise
                    except TelegramRetryAfter:
                        raise
                    except TelegramBadRequest as br_p:
                        br_low = str(br_p).lower()
                        if _is_blocked_bad_request(br_low):
                            self.blocked_users.add(uid)
                            raise TelegramForbiddenError(method=br_p.method, message=br_p.message)
                        if ("reply" in br_low or "replied" in br_low) and prev_reply_to_mid:
                            prev_reply_to_mid = None
                            continue
                        if prev_fid and attempt_idx == 0:
                            self._failed_media_ids.add(prev_fid)
                            current_content.setdefault("original_preview_fid", prev_fid)
                            prev_fid, prev_bytes = await self._prepare_nsfw_collage_preview(current_content, doc_fid, force_rebuild=True)
                            continue
                        res_p = None
                        break
                if res_p is not None:
                    pfid, _ = _extract_msg_file_and_thumb(res_p)
                    if pfid:
                        await self._persist_uploaded_preview_file_id(pfid, old_preview_fid=current_content.get("original_preview_fid"))
                    self.stats['success'] += 1
                    return res_p
                notice_plain = f"{plain_text}\n\n[HD-коллаж скрыт настройкой /nsfw on]".strip()
                msg_n = await self.bot_instance.send_message(
                    chat_id=uid,
                    text=notice_plain[:4096],
                    reply_to_message_id=prev_reply_to_mid,
                    reply_markup=kb,
                    disable_notification=is_sage,
                    request_timeout=request_timeout,
                )
                self.stats['success'] += 1
                return msg_n
            if ct in {'photo', 'video', 'animation', 'document', 'audio', 'voice'}:
                file_source = _plain_media_source(ct)
                if not file_source:
                    return await _send_plain_text_parts(reason, plain_text)
                common_plain_kwargs = {
                    'chat_id': uid,
                    'reply_to_message_id': reply_to_mid,
                    'reply_markup': self.final_keyboard,
                    'disable_notification': is_sage,
                    'request_timeout': request_timeout,
                }
                if has_spoiler and ct in {'photo', 'video', 'animation'}:
                    common_plain_kwargs['has_spoiler'] = True
                if ct == 'video':
                    common_plain_kwargs['supports_streaming'] = True
                send_method = getattr(self.bot_instance, f"send_{ct}")
                if get_telegram_utf16_len(plain_text) > 1024:
                    media_plain_kwargs = dict(common_plain_kwargs)
                    media_plain_kwargs.pop('reply_markup', None)
                    media_plain_kwargs[ct] = file_source
                    try:
                        media_msg = await send_method(**media_plain_kwargs)
                    except TelegramBadRequest as bad_req:
                        if ("reply" in str(bad_req).lower() or "replied" in str(bad_req).lower()) and media_plain_kwargs.get('reply_to_message_id'):
                            media_plain_kwargs['reply_to_message_id'] = None
                            media_msg = await send_method(**media_plain_kwargs)
                        else:
                            raise
                    if media_msg:
                        fid, thumb_fid = _extract_msg_file_and_thumb(media_msg)
                        if fid and isinstance(fid, str):
                            old_fid_val = current_content.get("original_file_id") or current_content.get("file_id")
                            self.content['file_id'] = fid
                            self.content_for_common['file_id'] = fid
                            current_content['file_id'] = fid
                            await self._record_healed_file_id(old_fid_val, fid, current_content.get("banner_filename"), new_thumb_fid=thumb_fid)
                    fb_res = await _send_plain_text_parts(
                        reason,
                        plain_text,
                        reply_to_id=media_msg.message_id,
                        include_keyboard=bool(self.final_keyboard),
                    )
                    fb_list = fb_res if isinstance(fb_res, list) else ([fb_res] if fb_res else [])
                    return [media_msg] + fb_list
                if plain_text:
                    common_plain_kwargs['caption'] = plain_text
                common_plain_kwargs[ct] = file_source
                try:
                    res = await send_method(**common_plain_kwargs)
                except TelegramBadRequest as bad_req:
                    if ("reply" in str(bad_req).lower() or "replied" in str(bad_req).lower()) and common_plain_kwargs.get('reply_to_message_id'):
                        common_plain_kwargs['reply_to_message_id'] = None
                        res = await send_method(**common_plain_kwargs)
                    else:
                        raise
                if res:
                    fid, thumb_fid = _extract_msg_file_and_thumb(res)
                    if fid and isinstance(fid, str):
                        old_fid_val = current_content.get("original_file_id") or current_content.get("file_id")
                        self.content['file_id'] = fid
                        self.content_for_common['file_id'] = fid
                        current_content['file_id'] = fid
                        await self._record_healed_file_id(old_fid_val, fid, current_content.get("banner_filename"), new_thumb_fid=thumb_fid)
                _log_plain_fallback(reason)
                self.stats['success'] += 1
                return res
            if ct == "media_group":
                if getattr(self, 'media_group_invalid_dimensions', False) or getattr(self, 'media_group_fallback_to_text', False):
                    return await _send_media_group_text_link_fallback(reason)
                media_group_build = []
                can_fit_caption = get_telegram_utf16_len(plain_text) <= 1024
                caption_for_group = plain_text if can_fit_caption else None
                for idx, item in enumerate(current_content.get('media') or []):
                    if not isinstance(item, dict):
                        if isinstance(item, str) and item.strip() and not item.strip().startswith('<'):
                            media_src = item
                            m_type = 'photo'
                        else:
                            continue
                    else:
                        media_src = item.get('media') or item.get('file_id')
                        if not media_src:
                            continue
                        if isinstance(media_src, str) and (media_src.strip().startswith('<') or not media_src.strip()):
                            continue
                        m_type = str(item.get('type') or '').split('.')[-1].lower() or 'photo'

                    cap = caption_for_group if idx == 0 else None
                    if m_type == 'photo':
                        media_group_build.append(InputMediaPhoto(media=media_src, caption=cap, has_spoiler=has_spoiler))
                    elif m_type == 'video':
                        media_group_build.append(InputMediaVideo(media=media_src, caption=cap, has_spoiler=has_spoiler, supports_streaming=True))
                    elif m_type == 'document':
                        media_group_build.append(InputMediaDocument(media=media_src, caption=cap))
                    elif m_type == 'audio':
                        media_group_build.append(InputMediaAudio(media=media_src, caption=cap))

                media_group_build = media_group_build[:10]
                if len(media_group_build) == 1:
                    single_item = media_group_build[0]
                    single_src = single_item.media
                    single_type = 'photo' if isinstance(single_item, InputMediaPhoto) else (
                        'video' if isinstance(single_item, InputMediaVideo) else (
                            'document' if isinstance(single_item, InputMediaDocument) else 'audio'
                        )
                    )
                    send_method = getattr(self.bot_instance, f"send_{single_type}")
                    common_single_kwargs = {
                        'chat_id': uid,
                        'reply_to_message_id': reply_to_mid,
                        'reply_markup': self.final_keyboard,
                        'disable_notification': is_sage,
                        'request_timeout': request_timeout,
                    }
                    if has_spoiler and single_type in ['photo', 'video']:
                        common_single_kwargs['has_spoiler'] = True
                    if single_type == 'video':
                        common_single_kwargs['supports_streaming'] = True
                    try:
                        if get_telegram_utf16_len(plain_text) <= 1024:
                            common_single_kwargs['caption'] = plain_text
                            common_single_kwargs[single_type] = single_src
                            res = await send_method(**common_single_kwargs)
                        else:
                            media_single_kwargs = dict(common_single_kwargs)
                            media_single_kwargs.pop('reply_markup', None)
                            media_single_kwargs[single_type] = single_src
                            media_msg = await send_method(**media_single_kwargs)
                            fb_res = await _send_plain_text_parts(
                                reason,
                                plain_text,
                                reply_to_id=media_msg.message_id,
                                include_keyboard=bool(self.final_keyboard),
                            )
                            fb_list = fb_res if isinstance(fb_res, list) else ([fb_res] if fb_res else [])
                            res = [media_msg] + fb_list
                        self.stats['success'] += 1
                        return res
                    except TelegramBadRequest as s_err:
                        err_s = s_err.message.lower()
                        if _is_blocked_bad_request(err_s):
                            self.blocked_users.add(uid)
                            raise TelegramForbiddenError(method=s_err.method, message=s_err.message)
                        if any(k in err_s for k in ("photo_invalid_dimensions", "webpage_media_empty", "webpage_curl_failed", "image_process_failed")):
                            self.media_group_fallback_to_text = True
                            self.media_group_invalid_dimensions = True
                            return await _send_media_group_text_link_fallback("plain_single_invalid_dimensions_or_webpage_failed")
                        return await _send_plain_text_parts(reason, plain_text)
                elif len(media_group_build) < 1:
                    return await _send_plain_text_parts(reason, plain_text)
                res = None
                plain_mg_reply_mid = reply_to_mid
                for _ in range(4):
                    if len(media_group_build) < 1:
                        break
                    try:
                        res = await self.bot_instance.send_media_group(
                            chat_id=uid,
                            media=media_group_build,
                            reply_to_message_id=plain_mg_reply_mid,
                            disable_notification=is_sage,
                            request_timeout=request_timeout,
                        )
                        break
                    except TelegramBadRequest as mg_err:
                        err_mg = mg_err.message.lower()
                        if _is_blocked_bad_request(err_mg):
                            self.blocked_users.add(uid)
                            raise TelegramForbiddenError(method=mg_err.method, message=mg_err.message)
                        m_bad = re.search(r'failed to send message #(\d+)', mg_err.message, re.IGNORECASE)
                        if m_bad:
                            bad_idx = int(m_bad.group(1)) - 1
                            if 0 <= bad_idx < len(media_group_build):
                                had_caption = bool(getattr(media_group_build[bad_idx], 'caption', None))
                                media_group_build.pop(bad_idx)
                                if had_caption and media_group_build and can_fit_caption:
                                    media_group_build[0].caption = plain_text
                                continue
                        if "message to be replied not found" in err_mg and plain_mg_reply_mid:
                            plain_mg_reply_mid = None
                            continue
                        if any(k in err_mg for k in ("photo_invalid_dimensions", "webpage_media_empty", "webpage_curl_failed", "image_process_failed")):
                            self.media_group_fallback_to_text = True
                            self.media_group_invalid_dimensions = True
                            return await _send_media_group_text_link_fallback("plain_fallback_invalid_dimensions_or_webpage_failed")
                        break
                if not res:
                    return await _send_plain_text_parts("media_group_plain_failed", plain_text)
                _log_plain_fallback(reason)
                if not can_fit_caption:
                    anchor_msg = res[0] if isinstance(res, list) else res
                    anchor_id = getattr(anchor_msg, "message_id", None)
                    fb_res = await _send_plain_text_parts(reason, plain_text, reply_to_id=anchor_id, include_keyboard=True)
                    res_list = list(res) if isinstance(res, list) else [res]
                    fb_list = fb_res if isinstance(fb_res, list) else ([fb_res] if fb_res else [])
                    return res_list + fb_list
                self.stats['success'] += 1
                return res
            if ct in ['sticker', 'video_note', 'dice']:
                text_result = await _send_plain_text_parts(reason, plain_text)
                media_res = None
                if ct == 'dice':
                    media_res = await self.bot_instance.send_dice(
                        chat_id=uid,
                        emoji=current_content.get('dice_emoji', '🎲'),
                        disable_notification=is_sage,
                        request_timeout=request_timeout,
                    )
                elif current_content.get("file_id"):
                    send_method = getattr(self.bot_instance, f"send_{ct}")
                    media_res = await send_method(
                        chat_id=uid,
                        **{ct: current_content.get("file_id")},
                        disable_notification=is_sage,
                        request_timeout=request_timeout,
                    )
                combined = []
                if isinstance(text_result, list):
                    combined.extend(text_result)
                elif text_result:
                    combined.append(text_result)
                if media_res:
                    combined.append(media_res)
                return combined if combined else text_result
            return await _send_plain_text_parts(reason, plain_text)

        for attempt in range(max_attempts):
            try:
                ct_raw = current_content["type"]
                ct = str(ct_raw).split('.')[-1].lower()
                common_kwargs = {
                    'chat_id': uid,
                    'reply_to_message_id': reply_to_mid,
                    'reply_markup': self.final_keyboard,
                    'disable_notification': is_sage,
                    'request_timeout': request_timeout,
                }
                if ct == 'text':
                    parts = split_text(full_text, 4096)
                    sent_msgs = []
                    for i, part in enumerate(parts):
                        try:
                            m = await self.bot_instance.send_message(
                                chat_id=uid, text=part, parse_mode="HTML",
                                reply_to_message_id=reply_to_mid if i == 0 else None,
                                reply_markup=self.final_keyboard if i == len(parts)-1 else None,
                                disable_notification=is_sage,
                                link_preview_options=LinkPreviewOptions(is_disabled=False, prefer_large_media=True),
                                request_timeout=request_timeout,
                            )
                        except TelegramBadRequest as wp_err:
                            wp_low = wp_err.message.lower()
                            if "webpage_media_empty" in wp_low or "webpage_curl_failed" in wp_low:
                                runtime_logger.debug(
                                    "delivery_text_webpage_preview_disabled post=%s uid=%s reason=%s",
                                    self.post_num, uid, wp_err.message,
                                )
                                m = await self.bot_instance.send_message(
                                    chat_id=uid, text=part, parse_mode="HTML",
                                    reply_to_message_id=reply_to_mid if i == 0 else None,
                                    reply_markup=self.final_keyboard if i == len(parts)-1 else None,
                                    disable_notification=is_sage,
                                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                                    request_timeout=request_timeout,
                                )
                            else:
                                raise
                        sent_msgs.append(m)
                    self.stats['success'] += 1
                    return sent_msgs
                elif ct in ['photo', 'video', 'animation', 'document', 'audio', 'voice']:
                    # Синхронизируемся с возможным уже вылеченным file_id/bytes от параллельной задачи
                    raw_fid_cur = current_content.get("file_id")
                    if isinstance(raw_fid_cur, str) and raw_fid_cur in getattr(self, "_healed_media_cache", {}):
                        current_content["original_file_id"] = raw_fid_cur
                        current_content["file_id"] = self._healed_media_cache[raw_fid_cur]
                        current_content.pop("image_bytes", None)
                        current_content.pop("voice_bytes", None)
                    elif self.content.get("file_id") and isinstance(self.content.get("file_id"), str) and not current_content.get("file_id"):
                        current_content["file_id"] = self.content["file_id"]
                    elif not current_content.get("voice_bytes") and isinstance(self.content.get("voice_bytes"), (bytes, bytearray)) and not current_content.get("file_id"):
                        current_content["voice_bytes"] = self.content["voice_bytes"]
                    elif not current_content.get("image_bytes") and isinstance(self.content.get("image_bytes"), (bytes, bytearray)) and not current_content.get("file_id"):
                        current_content["image_bytes"] = self.content["image_bytes"]

                    file_source = None
                    _cur_fid = current_content.get("file_id")
                    _cur_fid_valid = (
                        isinstance(_cur_fid, str)
                        and bool(_cur_fid.strip())
                        and not _cur_fid.strip().startswith('<')
                        and _cur_fid not in self._failed_media_ids
                    )
                    promoted_to_doc = False
                    if _cur_fid_valid:
                        file_source = _cur_fid
                    elif current_content.get("voice_bytes") and isinstance(current_content.get("voice_bytes"), (bytes, bytearray)):
                        file_source = BufferedInputFile(current_content["voice_bytes"], filename="roast.ogg")
                    elif current_content.get("image_bytes") and isinstance(current_content.get("image_bytes"), (bytes, bytearray)):
                        ib_len = len(current_content["image_bytes"])
                        if ct == 'photo':
                            if 10_485_760 < ib_len <= 52_428_800:
                                # Photo exceeds Telegram's 10MB photo ceiling but fits document 50MB ceiling!
                                ct = 'document'
                                promoted_to_doc = True
                                self.content['type'] = 'document'
                                self.content_for_common['type'] = 'document'
                                current_content['type'] = 'document'
                                filename = current_content.get("filename") or "image.jpg"
                            else:
                                filename = "file.jpg"
                        elif ct == 'animation':
                            filename = "file.gif"
                        elif ct == 'voice':
                            filename = "roast.ogg"
                        elif ct == 'audio':
                            filename = "audio.mp3"
                        elif ct == 'document':
                            filename = current_content.get("filename") or "collage.png"
                        else:
                            filename = "video.mp4"
                        file_source = BufferedInputFile(current_content["image_bytes"], filename=filename)
                    elif current_content.get("file_path") and isinstance(current_content.get("file_path"), str) and os.path.isfile(current_content["file_path"]):
                        try:
                            def _read_fp(p: str) -> bytes:
                                with open(p, "rb") as f:
                                    return f.read()
                            disk_bytes = await asyncio.to_thread(_read_fp, current_content["file_path"])
                            if disk_bytes:
                                ext = os.path.splitext(current_content["file_path"])[1].lstrip('.') or ("jpg" if ct == 'photo' else ("png" if ct == 'document' else "dat"))
                                if ct == 'photo' and 10_485_760 < len(disk_bytes) <= 52_428_800:
                                    ct = 'document'
                                    promoted_to_doc = True
                                    self.content['type'] = 'document'
                                    self.content_for_common['type'] = 'document'
                                    current_content['type'] = 'document'
                                _up_name = current_content.get("filename") or ("roast.ogg" if ct == 'voice' else f"file.{ext}")
                                file_source = BufferedInputFile(disk_bytes, filename=_up_name)
                        except Exception as fpe:
                            runtime_logger.warning("Error reading file_path in broadcaster: %s", fpe)
                    elif current_content.get("image_url") and isinstance(current_content.get("image_url"), str) and not current_content.get("image_url").strip().startswith('<'):
                        file_source = current_content["image_url"]
                    if (
                        (not file_source or (isinstance(file_source, str) and (file_source.strip().startswith('<') or not file_source.strip())))
                        and ct == 'voice'
                        and _is_ai_content(current_content)
                        and current_content.get("roast_text")
                        and not os.environ.get("PYTEST_CURRENT_TEST")
                    ):
                        async with self._media_heal_lock:
                            healed_fid = self.content.get("file_id")
                            healed_vb = self.content.get("voice_bytes")
                            if isinstance(healed_fid, str) and healed_fid.strip() and not healed_fid.strip().startswith('<') and healed_fid not in self._failed_media_ids:
                                current_content["file_id"] = healed_fid
                                file_source = healed_fid
                            elif isinstance(healed_vb, (bytes, bytearray)) and healed_vb:
                                current_content["voice_bytes"] = healed_vb
                                file_source = BufferedInputFile(healed_vb, filename="roast.ogg")
                            else:
                                try:
                                    from common.tts_engine import synthesize_cyberchad_voice_with_meta
                                    _synth_bytes, _ = await synthesize_cyberchad_voice_with_meta(
                                        str(current_content["roast_text"]),
                                        allow_female_fallback=False,
                                        allow_gemini=False,
                                    )
                                    if _synth_bytes:
                                        self.content["voice_bytes"] = _synth_bytes
                                        self.content_for_common["voice_bytes"] = _synth_bytes
                                        current_content["voice_bytes"] = _synth_bytes
                                        file_source = BufferedInputFile(_synth_bytes, filename="roast.ogg")
                                        runtime_logger.info(
                                            "delivery_ai_voice_resynthesized post=%s bytes=%s",
                                            self.post_num, len(_synth_bytes),
                                        )
                                except Exception as _resynth_err:
                                    runtime_logger.warning(
                                        "delivery_ai_voice_resynth_failed post=%s err=%s",
                                        self.post_num, _resynth_err,
                                    )
                    if (
                        (not file_source or (isinstance(file_source, str) and (file_source.strip().startswith('<') or not file_source.strip())))
                        and isinstance(current_content.get("banner_filename"), str)
                        and current_content.get("banner_filename").strip()
                    ):
                        _raw_bname = current_content["banner_filename"].strip()
                        _safe_bname = os.path.basename(_raw_bname.replace("\\", "/"))
                        if _safe_bname and _safe_bname == _raw_bname and _safe_bname not in (".", ".."):
                            try:
                                import banner_manager
                                _bdir = getattr(banner_manager, "BANNERS_DIR", None)
                                if _bdir:
                                    _bdir_real = os.path.realpath(str(_bdir))
                                    _bpath_real = os.path.realpath(os.path.join(_bdir_real, _safe_bname))
                                    if (
                                        os.path.commonpath([_bdir_real, _bpath_real]) == _bdir_real
                                        and os.path.isfile(_bpath_real)
                                    ):
                                        def _read_banner_fp(p: str) -> bytes:
                                            with open(p, "rb") as f:
                                                return f.read()
                                        _b_bytes = await asyncio.to_thread(_read_banner_fp, _bpath_real)
                                        if _b_bytes:
                                            if ct == 'photo' and 10_485_760 < len(_b_bytes) <= 52_428_800:
                                                ct = 'document'
                                                promoted_to_doc = True
                                                self.content['type'] = 'document'
                                                self.content_for_common['type'] = 'document'
                                                current_content['type'] = 'document'
                                            file_source = BufferedInputFile(_b_bytes, filename=_safe_bname)
                                            self.content["image_bytes"] = _b_bytes
                                            self.content_for_common["image_bytes"] = _b_bytes
                                            current_content["image_bytes"] = _b_bytes
                            except Exception as _b_err:
                                runtime_logger.warning(
                                    "Error reading banner_filename fallback in broadcaster post=%s: %s",
                                    self.post_num, _b_err,
                                )
                    if not file_source or (isinstance(file_source, str) and (file_source.strip().startswith('<') or not file_source.strip())):
                        return await _send_text_fallback("missing_or_invalid_file_source")
                    if self.media_url_text_fallback and current_content.get("image_url"):
                        return await _send_text_fallback("cached_bad_media_url")
                    if ct == 'photo' and hasattr(file_source, 'data') and 10_485_760 < len(file_source.data) <= 52_428_800:
                        ct = 'document'
                        promoted_to_doc = True
                        self.content['type'] = 'document'
                        self.content_for_common['type'] = 'document'
                        current_content['type'] = 'document'
                    if has_spoiler and ct in ['photo', 'video', 'animation']:
                        common_kwargs['has_spoiler'] = True
                    if ct == 'video':
                        common_kwargs['supports_streaming'] = True
                    if ct == 'document':
                        common_kwargs.pop('has_spoiler', None)
                    # Dual-ID privacy guard: sendDocument cannot carry has_spoiler and renders an unblurred preview.
                    # For /nsfw on recipients of an NSFW collage document, send a spoilered photo preview + HD button.
                    if ct == 'document' and has_spoiler and current_content.get("is_nsfw") and current_content.get("is_collage"):
                        doc_fid_hint = _cur_fid if _cur_fid_valid else None
                        dl_kb = self._build_collage_download_keyboard()
                        prev_fid, prev_bytes = await self._prepare_nsfw_collage_preview(current_content, doc_fid_hint)
                        prev_sent_msg = None
                        for prev_try in range(2):
                            if not (prev_fid or prev_bytes):
                                break
                            prev_kwargs = dict(common_kwargs)
                            prev_kwargs['has_spoiler'] = True
                            is_long_cap = get_telegram_utf16_len(full_text) > 1024
                            if is_long_cap:
                                prev_kwargs.pop('reply_markup', None)
                            else:
                                prev_kwargs['reply_markup'] = dl_kb
                                prev_kwargs['caption'] = full_text
                                prev_kwargs['parse_mode'] = "HTML"
                            try:
                                prev_sent_msg, prev_fid, prev_bytes = await self._send_collage_preview_singleflight(
                                    current_content=current_content,
                                    doc_fid_hint=doc_fid_hint,
                                    prev_fid=prev_fid,
                                    prev_bytes=prev_bytes,
                                    prev_kwargs=prev_kwargs,
                                    force_rebuild=(prev_try > 0),
                                )
                                break
                            except TelegramForbiddenError:
                                self.blocked_users.add(uid)
                                raise
                            except TelegramRetryAfter:
                                raise
                            except TelegramBadRequest as prev_br:
                                prev_low = str(prev_br).lower()
                                if _is_blocked_bad_request(prev_low):
                                    self.blocked_users.add(uid)
                                    raise TelegramForbiddenError(method=prev_br.method, message=prev_br.message)
                                if ("reply" in prev_low or "replied" in prev_low) and common_kwargs.get('reply_to_message_id'):
                                    common_kwargs['reply_to_message_id'] = None
                                    continue
                                if _telegram_parse_error(prev_low):
                                    return await _send_plain_media_fallback("preview_html_parse_error")
                                if prev_fid and prev_try == 0:
                                    self._failed_media_ids.add(prev_fid)
                                    current_content.setdefault("original_preview_fid", prev_fid)
                                    prev_fid, prev_bytes = await self._prepare_nsfw_collage_preview(current_content, doc_fid_hint, force_rebuild=True)
                                    continue
                                prev_sent_msg = None
                                break
                        if prev_sent_msg is not None:
                            new_pfid, _ = _extract_msg_file_and_thumb(prev_sent_msg)
                            if new_pfid:
                                await self._persist_uploaded_preview_file_id(new_pfid, old_preview_fid=current_content.get("original_preview_fid"))
                            if get_telegram_utf16_len(full_text) > 1024:
                                text_parts = split_text(full_text, 4096)
                                sent_text_msgs = []
                                anchor_mid = getattr(prev_sent_msg, "message_id", None)
                                for idx_p, part in enumerate(text_parts):
                                    try:
                                        txt_m = await self.bot_instance.send_message(
                                            chat_id=uid, text=part, parse_mode="HTML",
                                            reply_to_message_id=anchor_mid,
                                            reply_markup=dl_kb if idx_p == len(text_parts) - 1 else None,
                                            disable_notification=is_sage,
                                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                                            request_timeout=request_timeout,
                                        )
                                    except TelegramBadRequest as txt_br:
                                        if ("reply" in str(txt_br).lower() or "replied" in str(txt_br).lower()) and anchor_mid:
                                            anchor_mid = None
                                            txt_m = await self.bot_instance.send_message(
                                                chat_id=uid, text=part, parse_mode="HTML",
                                                reply_to_message_id=None,
                                                reply_markup=dl_kb if idx_p == len(text_parts) - 1 else None,
                                                disable_notification=is_sage,
                                                link_preview_options=LinkPreviewOptions(is_disabled=True),
                                                request_timeout=request_timeout,
                                            )
                                        elif _telegram_parse_error(str(txt_br).lower()):
                                            plain_p = html.unescape(clean_html_tags(part or "")) or part
                                            txt_m = await self.bot_instance.send_message(
                                                chat_id=uid, text=plain_p[:4096],
                                                reply_to_message_id=anchor_mid,
                                                reply_markup=dl_kb if idx_p == len(text_parts) - 1 else None,
                                                disable_notification=is_sage,
                                                link_preview_options=LinkPreviewOptions(is_disabled=True),
                                                request_timeout=request_timeout,
                                            )
                                        else:
                                            raise
                                    if txt_m:
                                        sent_text_msgs.append(txt_m)
                                self.stats['success'] += 1
                                return [prev_sent_msg] + sent_text_msgs
                            self.stats['success'] += 1
                            return prev_sent_msg
                        hidden_text = f"{full_text}\n\n🔞 <i>HD-коллаж скрыт настройкой</i> <code>/nsfw on</code>".strip()
                        res_notice = await self.bot_instance.send_message(
                            chat_id=uid,
                            text=hidden_text[:4096],
                            parse_mode="HTML",
                            reply_to_message_id=common_kwargs.get('reply_to_message_id'),
                            reply_markup=dl_kb,
                            disable_notification=is_sage,
                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                            request_timeout=request_timeout,
                        )
                        self.stats['success'] += 1
                        return res_notice
                    force_split_caption = bool(current_content.pop("_force_split_caption", False))
                    if force_split_caption or get_telegram_utf16_len(full_text) > 1024:
                        media_kwargs = dict(common_kwargs)
                        media_kwargs.pop('reply_markup', None)
                        media_msg = await self._send_raw_media_singleflight(
                            ct=ct,
                            file_source=file_source,
                            send_kwargs=media_kwargs,
                            current_content=current_content,
                            promoted_to_doc=promoted_to_doc or bool(current_content.get("_promoted_to_doc")),
                        )
                        text_parts = split_text(full_text, 4096)
                        sent_text_msgs = []
                        reply_anchor = getattr(media_msg, "message_id", None)
                        try:
                            for idx_part, part in enumerate(text_parts):
                                part_kb = self.final_keyboard if idx_part == len(text_parts) - 1 else None
                                try:
                                    txt_m = await self.bot_instance.send_message(
                                        chat_id=uid, text=part, parse_mode="HTML",
                                        reply_to_message_id=reply_anchor,
                                        reply_markup=part_kb,
                                        disable_notification=is_sage,
                                        link_preview_options=LinkPreviewOptions(is_disabled=False, prefer_large_media=True),
                                        request_timeout=request_timeout,
                                    )
                                except TelegramBadRequest as part_err:
                                    part_low = part_err.message.lower()
                                    if "message to be replied not found" in part_low and reply_anchor:
                                        reply_anchor = None
                                        try:
                                            txt_m = await self.bot_instance.send_message(
                                                chat_id=uid, text=part, parse_mode="HTML",
                                                reply_to_message_id=None,
                                                reply_markup=part_kb,
                                                disable_notification=is_sage,
                                                link_preview_options=LinkPreviewOptions(is_disabled=False, prefer_large_media=True),
                                                request_timeout=request_timeout,
                                            )
                                        except TelegramBadRequest as wp_part_err:
                                            if "webpage_media_empty" in wp_part_err.message.lower() or "webpage_curl_failed" in wp_part_err.message.lower():
                                                txt_m = await self.bot_instance.send_message(
                                                    chat_id=uid, text=part, parse_mode="HTML",
                                                    reply_to_message_id=None,
                                                    reply_markup=part_kb,
                                                    disable_notification=is_sage,
                                                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                                                    request_timeout=request_timeout,
                                                )
                                            else:
                                                raise
                                    elif "webpage_media_empty" in part_low or "webpage_curl_failed" in part_low:
                                        runtime_logger.debug(
                                            "delivery_followup_webpage_preview_disabled post=%s uid=%s reason=%s",
                                            self.post_num, uid, part_err.message,
                                        )
                                        txt_m = await self.bot_instance.send_message(
                                            chat_id=uid, text=part, parse_mode="HTML",
                                            reply_to_message_id=reply_anchor,
                                            reply_markup=part_kb,
                                            disable_notification=is_sage,
                                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                                            request_timeout=request_timeout,
                                        )
                                    else:
                                        raise
                                if txt_m:
                                    sent_text_msgs.append(txt_m)
                        except TelegramBadRequest as e:
                            if _telegram_parse_error(e.message.lower()):
                                fb_res = await _send_plain_text_parts(
                                    "telegram_rejected_html_after_media",
                                    _plain_delivery_text(),
                                    reply_to_id=reply_anchor,
                                    include_keyboard=bool(self.final_keyboard),
                                )
                                fb_list = fb_res if isinstance(fb_res, list) else ([fb_res] if fb_res else [])
                                return [media_msg] + fb_list
                            raise
                        self.stats['success'] += 1
                        return [media_msg] + sent_text_msgs
                    else:
                        common_kwargs['caption'] = full_text
                        common_kwargs['parse_mode'] = "HTML"
                        res = await self._send_raw_media_singleflight(
                            ct=ct,
                            file_source=file_source,
                            send_kwargs=common_kwargs,
                            current_content=current_content,
                            promoted_to_doc=promoted_to_doc or bool(current_content.get("_promoted_to_doc")),
                        )
                        self.stats['success'] += 1
                        return res
                elif ct == "media_group":
                    if getattr(self, 'media_group_invalid_dimensions', False):
                        return await _send_media_group_text_link_fallback("cached_media_group_invalid_dimensions")
                    if getattr(self, 'media_group_fallback_to_text', False):
                        return await _send_text_fallback("media_group_failed_previous_attempt")

                    if not current_content.get('media'):
                        return await _send_text_fallback("empty_media_group")

                    can_fit_caption = get_telegram_utf16_len(full_text) <= 1024
                    caption_for_group = full_text if can_fit_caption else None

                    raw_media_list = current_content.get('media') or []
                    if self._mg_orig_indices is None or len(self._mg_orig_indices) != len(raw_media_list):
                        self._mg_orig_indices = list(range(len(raw_media_list)))
                    media_group_build = []
                    media_group_orig_indices: list[int] = []
                    for idx, item in enumerate(raw_media_list):
                        if not isinstance(item, dict):
                            if isinstance(item, str) and item.strip() and not item.strip().startswith('<'):
                                media_src = item
                                m_type = 'photo'
                            else:
                                continue
                        else:
                            media_src = item.get('media') or item.get('file_id')
                            m_type = str(item.get('type') or '').split('.')[-1].lower() or 'photo'
                            if isinstance(media_src, str) and (media_src.strip().startswith('<') or not media_src.strip()):
                                media_src = None
                            if not media_src:
                                item_bytes = item.get('image_bytes')
                                item_fp = item.get('file_path')
                                if isinstance(item_bytes, (bytes, bytearray)) and item_bytes:
                                    ext = "mp4" if m_type in ("video", "animation") else ("mp3" if m_type == "audio" else "jpg")
                                    media_src = BufferedInputFile(bytes(item_bytes), filename=item.get('filename') or f"album_{idx}.{ext}")
                                elif isinstance(item_fp, str) and os.path.isfile(item_fp):
                                    try:
                                        def _read_mg_fp(p: str) -> bytes:
                                            with open(p, "rb") as f:
                                                return f.read()
                                        disk_bytes = await asyncio.to_thread(_read_mg_fp, item_fp)
                                        if disk_bytes:
                                            ext = os.path.splitext(item_fp)[1].lstrip('.') or ("mp4" if m_type in ("video", "animation") else ("mp3" if m_type == "audio" else "jpg"))
                                            media_src = BufferedInputFile(disk_bytes, filename=item.get('filename') or f"album_{idx}.{ext}")
                                    except Exception as mg_fpe:
                                        runtime_logger.warning("Error reading media_group file_path post=%s idx=%s: %s", self.post_num, idx, mg_fpe)
                            if not media_src:
                                continue

                        cap = caption_for_group if not media_group_build else None

                        if m_type == 'photo':
                            media_group_build.append(InputMediaPhoto(media=media_src, caption=cap, parse_mode="HTML" if cap else None, has_spoiler=has_spoiler))
                            media_group_orig_indices.append(self._mg_orig_indices[idx])
                        elif m_type == 'video':
                            media_group_build.append(InputMediaVideo(media=media_src, caption=cap, parse_mode="HTML" if cap else None, has_spoiler=has_spoiler, supports_streaming=True))
                            media_group_orig_indices.append(self._mg_orig_indices[idx])
                        elif m_type == 'document':
                            media_group_build.append(InputMediaDocument(media=media_src, caption=cap, parse_mode="HTML" if cap else None))
                            media_group_orig_indices.append(self._mg_orig_indices[idx])
                        elif m_type == 'audio':
                            media_group_build.append(InputMediaAudio(media=media_src, caption=cap, parse_mode="HTML" if cap else None))
                            media_group_orig_indices.append(self._mg_orig_indices[idx])

                    media_group_build = media_group_build[:10]
                    media_group_orig_indices = media_group_orig_indices[:10]
                    if len(media_group_build) < 1:
                        runtime_logger.warning(f"⚠️ [MEDIA_GROUP] Post #{self.post_num} has 0 valid media items. Falling back to text to preserve post.")
                        self.media_group_fallback_to_text = True
                        return await _send_text_fallback("not_enough_valid_media_in_group")

                    res = None
                    max_prune_attempts = 5
                    for prune_round in range(max_prune_attempts):
                        if len(media_group_build) < 1:
                            break
                        if len(media_group_build) == 1:
                            single_item = media_group_build[0]
                            single_src = single_item.media
                            single_type = 'photo' if isinstance(single_item, InputMediaPhoto) else (
                                'video' if isinstance(single_item, InputMediaVideo) else (
                                    'document' if isinstance(single_item, InputMediaDocument) else 'audio'
                                )
                            )
                            if single_type == 'photo':
                                src_size = 0
                                if hasattr(single_src, 'data'):
                                    src_size = len(single_src.data)
                                elif isinstance(single_src, (bytes, bytearray)):
                                    src_size = len(single_src)
                                if 10_485_760 < src_size <= 52_428_800:
                                    single_type = 'document'
                            send_method = getattr(self.bot_instance, f"send_{single_type}", None)
                            use_single = True
                            if not callable(send_method) or (not inspect.iscoroutinefunction(send_method) and inspect.iscoroutinefunction(getattr(self.bot_instance, "send_media_group", None))):
                                use_single = False
                            if not use_single:
                                try:
                                    res = await self.bot_instance.send_media_group(
                                        chat_id=uid, media=media_group_build,
                                        reply_to_message_id=reply_to_mid,
                                        disable_notification=is_sage,
                                        request_timeout=request_timeout,
                                    )
                                    break
                                except (TelegramForbiddenError, TelegramRetryAfter):
                                    raise
                                except TelegramBadRequest as single_mg_err:
                                    err_smg = single_mg_err.message.lower()
                                    if _is_blocked_bad_request(err_smg):
                                        self.blocked_users.add(uid)
                                        raise TelegramForbiddenError(method=single_mg_err.method, message=single_mg_err.message)
                                    if "message to be replied not found" in err_smg and reply_to_mid:
                                        reply_to_mid = None
                                        continue
                                    if any(k in err_smg for k in ("photo_invalid_dimensions", "webpage_media_empty", "webpage_curl_failed", "image_process_failed")):
                                        self.media_group_fallback_to_text = True
                                        self.media_group_invalid_dimensions = True
                                        return await _send_media_group_text_link_fallback("single_media_group_webpage_failed")
                                    self.media_group_fallback_to_text = True
                                    return await _send_text_fallback("single_media_group_bad_request")

                            common_single_kwargs = {
                                'chat_id': uid,
                                'reply_to_message_id': reply_to_mid,
                                'reply_markup': self.final_keyboard,
                                'disable_notification': is_sage,
                                'request_timeout': request_timeout,
                            }
                            if has_spoiler and single_type in ['photo', 'video']:
                                common_single_kwargs['has_spoiler'] = True
                            if single_type == 'video':
                                common_single_kwargs['supports_streaming'] = True
                            try:
                                if get_telegram_utf16_len(full_text) <= 1024:
                                    common_single_kwargs['caption'] = full_text
                                    common_single_kwargs['parse_mode'] = "HTML"
                                    common_single_kwargs[single_type] = single_src
                                    res = await send_method(**common_single_kwargs)
                                else:
                                    media_single_kwargs = dict(common_single_kwargs)
                                    media_single_kwargs.pop('reply_markup', None)
                                    media_single_kwargs[single_type] = single_src
                                    media_msg = await send_method(**media_single_kwargs)
                                    text_parts = split_text(full_text, 4096)
                                    sent_followups = []
                                    for p_idx, part in enumerate(text_parts):
                                        txt_m = await self.bot_instance.send_message(
                                            chat_id=uid, text=part, parse_mode="HTML",
                                            reply_to_message_id=media_msg.message_id,
                                            reply_markup=self.final_keyboard if p_idx == len(text_parts) - 1 else None,
                                            disable_notification=is_sage,
                                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                                            request_timeout=request_timeout,
                                        )
                                        if txt_m:
                                            sent_followups.append(txt_m)
                                    res = [media_msg] + sent_followups if sent_followups else media_msg
                                break
                            except TelegramBadRequest as single_err:
                                err_single = single_err.message.lower()
                                if _is_blocked_bad_request(err_single):
                                    self.blocked_users.add(uid)
                                    raise TelegramForbiddenError(method=single_err.method, message=single_err.message)
                                if "message to be replied not found" in err_single and reply_to_mid:
                                    reply_to_mid = None
                                    continue
                                if single_type == 'photo' and ("too big" in err_single or "file of size" in err_single or "photo_invalid_dimensions" in err_single):
                                    runtime_logger.info(f"ℹ️ [MEDIA_FALLBACK] Single media photo too big ({single_err.message}). Retrying as send_document...")
                                    try:
                                        doc_kwargs = dict(common_single_kwargs)
                                        doc_kwargs.pop('photo', None)
                                        doc_kwargs.pop('has_spoiler', None)
                                        doc_kwargs['document'] = single_src
                                        if get_telegram_utf16_len(full_text) <= 1024:
                                            doc_kwargs['caption'] = full_text
                                            doc_kwargs['parse_mode'] = "HTML"
                                            res = await self.bot_instance.send_document(**doc_kwargs)
                                        else:
                                            doc_kwargs.pop('reply_markup', None)
                                            media_msg = await self.bot_instance.send_document(**doc_kwargs)
                                            text_parts = split_text(full_text, 4096)
                                            sent_followups = []
                                            for p_idx, part in enumerate(text_parts):
                                                txt_m = await self.bot_instance.send_message(
                                                    chat_id=uid, text=part, parse_mode="HTML",
                                                    reply_to_message_id=media_msg.message_id,
                                                    reply_markup=self.final_keyboard if p_idx == len(text_parts) - 1 else None,
                                                    disable_notification=is_sage,
                                                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                                                    request_timeout=request_timeout,
                                                )
                                                if txt_m:
                                                    sent_followups.append(txt_m)
                                            res = [media_msg] + sent_followups if sent_followups else media_msg
                                        break
                                    except Exception as doc_err:
                                        runtime_logger.debug(f"Document fallback in single_media_fallback failed: {doc_err}")
                                if any(k in err_single for k in ("photo_invalid_dimensions", "webpage_media_empty", "webpage_curl_failed", "image_process_failed")):
                                    self.media_group_fallback_to_text = True
                                    self.media_group_invalid_dimensions = True
                                    return await _send_media_group_text_link_fallback("single_media_invalid_dimensions_or_webpage_failed")
                                runtime_logger.warning(f"⚠️ [SINGLE_MEDIA_FALLBACK] Failed to send single media item: {single_err}. Falling back to text.")
                                self.media_group_fallback_to_text = True
                                return await _send_text_fallback("single_media_failed_fallback")

                        try:
                            res = await self.bot_instance.send_media_group(
                                chat_id=uid, media=media_group_build,
                                reply_to_message_id=reply_to_mid,
                                disable_notification=is_sage,
                                request_timeout=request_timeout,
                            )
                            break
                        except TelegramForbiddenError:
                            self.blocked_users.add(uid)
                            raise
                        except TelegramRetryAfter:
                            raise
                        except TelegramBadRequest as mg_err:
                            err_low = mg_err.message.lower()
                            if _is_blocked_bad_request(err_low):
                                self.blocked_users.add(uid)
                                raise TelegramForbiddenError(method=mg_err.method, message=mg_err.message)
                            if "message to be replied not found" in err_low and reply_to_mid:
                                reply_to_mid = None
                                continue
                            if _telegram_parse_error(err_low):
                                for item in media_group_build:
                                    if getattr(item, 'caption', None):
                                        item.caption = html.unescape(clean_html_tags(item.caption or ""))
                                        item.parse_mode = None
                                continue
                            # Healing cross-bot wrong file_id in media_group (singleflight lock)
                            is_mg_wrong_fid = any(k in err_low for k in (
                                "wrong remote file identifier", "wrong file identifier",
                                "invalid file_id", "file_id_invalid", "wrong padding", "unserialize"
                            ))
                            m_bad_heal = re.search(r'failed to send message #(\d+)', mg_err.message, re.IGNORECASE)
                            if is_mg_wrong_fid:
                                healed_any = False
                                async with self._media_heal_lock:
                                    indices_to_check = (
                                        [int(m_bad_heal.group(1)) - 1]
                                        if m_bad_heal and 0 <= (int(m_bad_heal.group(1)) - 1) < len(media_group_build)
                                        else list(range(len(media_group_build)))
                                    )
                                    for h_idx in indices_to_check:
                                        cur_item = media_group_build[h_idx]
                                        cur_src = getattr(cur_item, "media", None)
                                        if not isinstance(cur_src, str) or cur_src.startswith("http"):
                                            continue
                                        if cur_src in self._healed_media_cache:
                                            cur_item.media = self._healed_media_cache[cur_src]
                                            healed_any = True
                                            continue
                                        mirrored = await self._lookup_bot_mirror(cur_src)
                                        if mirrored:
                                            self._healed_media_cache[cur_src] = mirrored
                                            cur_item.media = mirrored
                                            healed_any = True
                                            continue
                                        if cur_src not in self._failed_media_ids:
                                            fb_mg, fn_mg = await self._download_media_bytes_resilient(cur_src)
                                            if fb_mg:
                                                buf_mg = BufferedInputFile(fb_mg, filename=fn_mg or f"album_{h_idx}.dat")
                                                cur_item.media = buf_mg
                                                h_orig = media_group_orig_indices[h_idx] if h_idx < len(media_group_orig_indices) else None
                                                if h_orig is not None and self._mg_orig_indices and h_orig in self._mg_orig_indices:
                                                    h_pos = self._mg_orig_indices.index(h_orig)
                                                    if self.content.get("media") and h_pos < len(self.content["media"]) and isinstance(self.content["media"][h_pos], dict):
                                                        self.content["media"][h_pos].setdefault("original_file_id", cur_src)
                                                healed_any = True
                                            else:
                                                self._failed_media_ids.add(cur_src)
                                if healed_any:
                                    continue
                            # Extract failed message index if reported by Telegram: "failed to send message #N"
                            m_bad = m_bad_heal
                            if m_bad and "media_invalid" not in err_low and len(media_group_build) > 1:
                                bad_idx = int(m_bad.group(1)) - 1
                                if 0 <= bad_idx < len(media_group_build):
                                    runtime_logger.warning(
                                        f"⚠️ [MEDIA_GROUP_PRUNE] Post #{self.post_num}: Pruning rejected media item #{bad_idx + 1} ({mg_err.message})"
                                    )
                                    had_caption = bool(getattr(media_group_build[bad_idx], 'caption', None))
                                    media_group_build.pop(bad_idx)
                                    pop_orig = media_group_orig_indices.pop(bad_idx) if bad_idx < len(media_group_orig_indices) else None
                                    if pop_orig is not None and self._mg_orig_indices and pop_orig in self._mg_orig_indices:
                                        src_pos = self._mg_orig_indices.index(pop_orig)
                                        if self.content.get('media') and src_pos < len(self.content['media']):
                                            self.content['media'].pop(src_pos)
                                        self._mg_orig_indices.pop(src_pos)
                                        if self.content_for_common.get('media') is not self.content.get('media'):
                                            if self.content_for_common.get('media') and src_pos < len(self.content_for_common['media']):
                                                self.content_for_common['media'].pop(src_pos)
                                    if had_caption and media_group_build and can_fit_caption:
                                        media_group_build[0].caption = full_text
                                        media_group_build[0].parse_mode = "HTML"
                                    continue
                            # Handle MEDIA_INVALID / WEBPAGE failures: when media rejected, fallback directly to text link
                            if any(k in err_low for k in ("media_invalid", "webpage_media_empty", "webpage_curl_failed", "image_process_failed")):
                                runtime_logger.warning(
                                    f"⚠️ [MEDIA_GROUP_FAILED] Post #{self.post_num} rejected by Telegram: {mg_err.message}. "
                                    f"Switching to resilient text delivery to protect queue and deliver user post."
                                )
                                self.media_group_fallback_to_text = True
                                return await _send_media_group_text_link_fallback("media_group_rejected_fallback")
                            if m_bad:
                                bad_idx = int(m_bad.group(1)) - 1
                                if 0 <= bad_idx < len(media_group_build):
                                    runtime_logger.warning(
                                        f"⚠️ [MEDIA_GROUP_PRUNE] Post #{self.post_num}: Pruning rejected media item #{bad_idx + 1} ({mg_err.message})"
                                    )
                                    had_caption = bool(getattr(media_group_build[bad_idx], 'caption', None))
                                    media_group_build.pop(bad_idx)
                                    pop_orig = media_group_orig_indices.pop(bad_idx) if bad_idx < len(media_group_orig_indices) else None
                                    if pop_orig is not None and self._mg_orig_indices and pop_orig in self._mg_orig_indices:
                                        src_pos = self._mg_orig_indices.index(pop_orig)
                                        if self.content.get('media') and src_pos < len(self.content['media']):
                                            self.content['media'].pop(src_pos)
                                        self._mg_orig_indices.pop(src_pos)
                                        if self.content_for_common.get('media') is not self.content.get('media'):
                                            if self.content_for_common.get('media') and src_pos < len(self.content_for_common['media']):
                                                self.content_for_common['media'].pop(src_pos)
                                    if had_caption and media_group_build and can_fit_caption:
                                        media_group_build[0].caption = full_text
                                        media_group_build[0].parse_mode = "HTML"
                                    continue
                            # If album rejection has no specific index, break to sequential fallback
                            runtime_logger.warning(
                                f"⚠️ [MEDIA_GROUP_FALLBACK] Post #{self.post_num}: send_media_group rejected ({mg_err.message}). Attempting sequential single media delivery..."
                            )
                            break

                    sent_orig_indices: list[int] | None = None
                    if not res and media_group_build:
                        sent_individual_msgs = []
                        sent_orig_indices = []
                        caption_delivered = False
                        for idx, m_item in enumerate(list(media_group_build)):
                            orig_slot = media_group_orig_indices[idx] if idx < len(media_group_orig_indices) else idx
                            m_type = 'photo' if isinstance(m_item, InputMediaPhoto) else (
                                'video' if isinstance(m_item, InputMediaVideo) else (
                                    'document' if isinstance(m_item, InputMediaDocument) else 'audio'
                                )
                            )
                            send_fn = getattr(self.bot_instance, f"send_{m_type}", None)
                            if not callable(send_fn):
                                continue
                            cap = full_text if (not caption_delivered and can_fit_caption) else None
                            item_kwargs = {
                                'chat_id': uid,
                                'reply_to_message_id': reply_to_mid if not sent_individual_msgs else sent_individual_msgs[0].message_id,
                                'disable_notification': is_sage,
                                'request_timeout': request_timeout,
                            }
                            if has_spoiler and m_type in ['photo', 'video']:
                                item_kwargs['has_spoiler'] = True
                            if m_type == 'video':
                                item_kwargs['supports_streaming'] = True
                            if cap:
                                item_kwargs['caption'] = cap
                                item_kwargs['parse_mode'] = "HTML"
                            item_kwargs[m_type] = m_item.media
                            try:
                                sent_m = await send_fn(**item_kwargs)
                                if sent_m:
                                    sent_individual_msgs.append(sent_m)
                                    sent_orig_indices.append(orig_slot)
                                    if cap:
                                        caption_delivered = True
                            except TelegramBadRequest as ind_err:
                                ind_low = ind_err.message.lower()
                                if _is_blocked_bad_request(ind_low):
                                    self.blocked_users.add(uid)
                                    raise TelegramForbiddenError(method=ind_err.method, message=ind_err.message)
                                if "message to be replied not found" in ind_low and item_kwargs.get('reply_to_message_id'):
                                    if not sent_individual_msgs:
                                        reply_to_mid = None
                                    item_kwargs['reply_to_message_id'] = None
                                    try:
                                        sent_m = await send_fn(**item_kwargs)
                                        if sent_m:
                                            sent_individual_msgs.append(sent_m)
                                            sent_orig_indices.append(orig_slot)
                                            if cap:
                                                caption_delivered = True
                                        continue
                                    except (TelegramForbiddenError, TelegramRetryAfter):
                                        raise
                                    except TelegramBadRequest as ind_retry_err:
                                        if _is_blocked_bad_request(ind_retry_err.message.lower()):
                                            self.blocked_users.add(uid)
                                            raise TelegramForbiddenError(method=ind_retry_err.method, message=ind_retry_err.message)
                                        runtime_logger.debug(f"Retry without reply_to failed in sequential fallback: {ind_retry_err}")
                                    except Exception as ind_retry_err:
                                        runtime_logger.debug(f"Retry without reply_to failed in sequential fallback: {ind_retry_err}")
                                if m_type == 'photo' and ("too big" in ind_low or "file of size" in ind_low or "photo_invalid_dimensions" in ind_low):
                                    try:
                                        doc_kwargs = dict(item_kwargs)
                                        doc_kwargs.pop('photo', None)
                                        doc_kwargs.pop('has_spoiler', None)
                                        doc_kwargs['document'] = m_item.media
                                        sent_m = await self.bot_instance.send_document(**doc_kwargs)
                                        if sent_m:
                                            sent_individual_msgs.append(sent_m)
                                            sent_orig_indices.append(orig_slot)
                                            if cap:
                                                caption_delivered = True
                                            continue
                                    except Exception as doc_err:
                                        runtime_logger.debug(f"Document fallback after photo rejection failed: {doc_err}")
                                runtime_logger.debug(f"Skipping broken item in sequential fallback: {ind_err}")
                            except (TelegramForbiddenError, TelegramRetryAfter):
                                raise
                            except Exception:
                                pass

                        if sent_individual_msgs:
                            res = list(sent_individual_msgs)
                            if not caption_delivered and full_text:
                                anchor_id = sent_individual_msgs[0].message_id
                                text_parts = split_text(full_text, 4096)
                                for p_idx, part in enumerate(text_parts):
                                    try:
                                        txt_m = await self.bot_instance.send_message(
                                            chat_id=uid, text=part, parse_mode="HTML",
                                            reply_to_message_id=anchor_id,
                                            reply_markup=self.final_keyboard if p_idx == len(text_parts) - 1 else None,
                                            disable_notification=is_sage,
                                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                                            request_timeout=request_timeout,
                                        )
                                        if txt_m:
                                            res.append(txt_m)
                                    except Exception:
                                        pass
                        else:
                            runtime_logger.warning(
                                f"⚠️ [MEDIA_GROUP_FAILED] All media items in post #{self.post_num} rejected. Switching to resilient text delivery."
                            )
                            self.media_group_fallback_to_text = True
                            return await _send_text_fallback("media_group_rejected_fallback")

                    # Cache file_ids from Telegram response so subsequent recipients in the broadcast
                    # send pre-warmed file_id references instead of re-uploading raw bytes.
                    res_msgs = res if isinstance(res, list) else ([res] if res is not None else [])
                    if res_msgs and self.content.get('media'):
                        effective_orig_indices = sent_orig_indices if sent_orig_indices is not None else media_group_orig_indices
                        uploaded_mg_items: list[tuple[int, str, str]] = []
                        updated_positions: list[int] = []
                        build_idx = 0
                        for sent_m in res_msgs:
                            fid = None
                            m_type_sent = None
                            if getattr(sent_m, 'photo', None):
                                fid = sent_m.photo[-1].file_id
                                m_type_sent = 'photo'
                            elif getattr(sent_m, 'video', None):
                                fid = sent_m.video.file_id
                                m_type_sent = 'video'
                            elif getattr(sent_m, 'document', None):
                                fid = sent_m.document.file_id
                                m_type_sent = 'document'
                            elif getattr(sent_m, 'audio', None):
                                fid = sent_m.audio.file_id
                                m_type_sent = 'audio'
                            if not (fid and isinstance(fid, str)):
                                continue
                            orig_idx = effective_orig_indices[build_idx] if build_idx < len(effective_orig_indices) else None
                            cur_pos = None
                            if orig_idx is not None and self._mg_orig_indices and orig_idx in self._mg_orig_indices:
                                cur_pos = self._mg_orig_indices.index(orig_idx)
                            elif build_idx < len(self.content['media']):
                                cur_pos = build_idx
                                orig_idx = self._mg_orig_indices[cur_pos] if (self._mg_orig_indices and cur_pos < len(self._mg_orig_indices)) else build_idx
                            if cur_pos is not None and cur_pos < len(self.content['media']):
                                item = self.content['media'][cur_pos]
                                if isinstance(item, dict):
                                    old_item_fid = item.get('original_file_id') or (item.get('file_id') if isinstance(item.get('file_id'), str) else None)
                                    if isinstance(old_item_fid, str) and old_item_fid.strip().startswith('<'):
                                        old_item_fid = None
                                    eff_type = m_type_sent or str(item.get('type') or 'photo').split('.')[-1].lower()
                                    item['media'] = fid
                                    item['file_id'] = fid
                                    uploaded_mg_items.append((int(orig_idx), eff_type, fid))
                                    updated_positions.append(cur_pos)
                                    await self._record_healed_file_id(old_item_fid, fid)
                            build_idx += 1
                        if uploaded_mg_items:
                            persisted_ok = await self._persist_uploaded_media_group_file_ids(uploaded_mg_items)
                            if persisted_ok:
                                for pos in updated_positions:
                                    if pos < len(self.content['media']) and isinstance(self.content['media'][pos], dict):
                                        self.content['media'][pos].pop('file_path', None)
                                        self.content['media'][pos].pop('image_bytes', None)
                        if self.content_for_common.get('media'):
                            self.content_for_common['media'] = self.content['media']

                    sent_text_msgs = []
                    if not can_fit_caption:
                        anchor_msg = res[0] if isinstance(res, list) else res
                        anchor_id = getattr(anchor_msg, "message_id", None)
                        text_parts = split_text(full_text, 4096)
                        try:
                            for p_idx, part in enumerate(text_parts):
                                kb_part = self.final_keyboard if p_idx == len(text_parts) - 1 else None
                                try:
                                    txt_m = await self.bot_instance.send_message(
                                        chat_id=uid, text=part, parse_mode="HTML",
                                        reply_to_message_id=anchor_id,
                                        reply_markup=kb_part,
                                        disable_notification=is_sage,
                                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                                        request_timeout=request_timeout,
                                    )
                                except TelegramBadRequest as part_err:
                                    if "message to be replied not found" in part_err.message.lower() and anchor_id:
                                        anchor_id = None
                                        txt_m = await self.bot_instance.send_message(
                                            chat_id=uid, text=part, parse_mode="HTML",
                                            reply_to_message_id=None,
                                            reply_markup=kb_part,
                                            disable_notification=is_sage,
                                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                                            request_timeout=request_timeout,
                                        )
                                    else:
                                        raise
                                if txt_m:
                                    sent_text_msgs.append(txt_m)
                        except TelegramBadRequest as e:
                            if _telegram_parse_error(e.message.lower()):
                                fb_res = await _send_plain_text_parts(
                                    "telegram_rejected_html_after_media_group",
                                    _plain_delivery_text(),
                                    reply_to_id=anchor_id,
                                    include_keyboard=True,
                                )
                                fb_list = fb_res if isinstance(fb_res, list) else ([fb_res] if fb_res else [])
                                res_list = list(res) if isinstance(res, list) else [res]
                                return res_list + fb_list
                            raise

                    self.stats['success'] += 1
                    if sent_text_msgs:
                        res_list = list(res) if isinstance(res, list) else [res]
                        return res_list + sent_text_msgs
                    return res
                elif ct in ['sticker', 'video_note', 'dice']:
                    if ct == 'dice':
                        parts = split_text(full_text, 4096) if full_text else []
                        for p_idx, part in enumerate(parts):
                            await self.bot_instance.send_message(
                                uid,
                                part,
                                parse_mode="HTML",
                                reply_to_message_id=reply_to_mid if p_idx == 0 else None,
                                disable_notification=is_sage,
                                request_timeout=request_timeout,
                            )
                        res = await self.bot_instance.send_dice(
                            chat_id=uid,
                            emoji=current_content.get('dice_emoji', '🎲'),
                            disable_notification=is_sage,
                            request_timeout=request_timeout,
                        )
                    else:
                        file_id = current_content.get("file_id")
                        if not file_id or (isinstance(file_id, str) and not file_id.strip()):
                            self.stats['errors'] += 1
                            if not getattr(self, '_missing_media_fid_warned', False):
                                self._missing_media_fid_warned = True
                                runtime_logger.warning(
                                    f"⚠️ [MISSING_MEDIA_FILE_ID] Post #{self.post_num}: skipping {ct} delivery with empty/missing file_id."
                                )
                            return None
                        common_kwargs[ct] = file_id
                        send_method = getattr(self.bot_instance, f"send_{ct}")
                        res = await send_method(**common_kwargs)
                    self.stats['success'] += 1
                    return res
            except TelegramBadRequest as e:
                err_low = e.message.lower()
                if _is_blocked_bad_request(err_low):
                    self.blocked_users.add(uid)
                    raise TelegramForbiddenError(method=e.method, message=e.message)
                is_photo_size_err = ct == 'photo' and (
                    "too big for a photo" in err_low
                    or "photo_invalid_dimensions" in err_low
                    or ("file of size" in err_low and "photo" in err_low)
                )
                if is_photo_size_err and not getattr(self, f'_photo_doc_tried_{uid}', False):
                    setattr(self, f'_photo_doc_tried_{uid}', True)
                    runtime_logger.info(
                        f"ℹ️ [PHOTO_SIZE_FALLBACK] Photo invalid dimensions or too big in post #{self.post_num} ({e.message}). Retrying as send_document..."
                    )
                    current_content['type'] = 'document'
                    current_content['_promoted_to_doc'] = True
                    continue
                if ct == 'text' and ("webpage_media_empty" in err_low or "webpage_curl_failed" in err_low):
                    runtime_logger.debug(
                        "delivery_outer_text_webpage_preview_disabled post=%s uid=%s reason=%s",
                        self.post_num, uid, e.message,
                    )
                    return await _send_plain_text_parts("webpage_media_empty_disabled_preview")
                if any(k in err_low for k in ("photo_invalid_dimensions", "webpage_media_empty", "webpage_curl_failed", "image_process_failed")):
                    if ct == "voice":
                        return await _send_text_fallback("voice_media_error")
                    if current_content.get("image_url"):
                        self.media_url_text_fallback = True
                        return await _send_text_fallback("telegram_rejected_media_url")
                    self.media_group_fallback_to_text = True
                    self.media_group_invalid_dimensions = True
                    return await _send_media_group_text_link_fallback("outer_photo_invalid_dimensions_or_webpage_empty")
                if any(k in err_low for k in ("media_caption_too_long", "caption is too long", "caption_too_long")):
                    if not getattr(self, f'_caption_split_tried_{uid}', False):
                        setattr(self, f'_caption_split_tried_{uid}', True)
                        current_content["_force_split_caption"] = True
                        continue
                if _telegram_parse_error(err_low):
                    return await _send_plain_media_fallback("telegram_rejected_html")
                if (
                    current_content.get("image_url")
                    and (
                        "wrong type of the web page content" in err_low
                        or "failed to get http url content" in err_low
                        or "wrong file identifier/http url specified" in err_low
                        or "webpage_curl_failed" in err_low
                        or "webpage_media_empty" in err_low
                        or "image_process_failed" in err_low
                    )
                ):
                    self.media_url_text_fallback = True
                    return await _send_text_fallback("telegram_rejected_media_url")
                if "too big" in err_low or "file of size" in err_low:
                    if current_content.get('type') == 'media_group' and current_content.get('media'):
                        print(f"⚠️[Anti-Fat] Пост #{self.post_num}: Обнаружен жирный файл. Запуск фильтрации...")
                        clean_media_list = []
                        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False), connector_owner=True) as head_session:
                            for item in current_content['media']:
                                if not isinstance(item, dict):
                                    continue
                                media_obj = item.get('media') or item.get('file_id')
                                should_skip = False
                                if hasattr(media_obj, 'data'):
                                    obj_size = len(media_obj.data)
                                    if obj_size > 52_428_800:
                                        print(f"   🗑 Исключен BufferedInputFile (>50MB: {obj_size/1024/1024:.2f} MB)")
                                        should_skip = True
                                    elif obj_size > 10_485_760:
                                        if item.get('type') == 'photo':
                                            item['type'] = 'document'
                                elif isinstance(media_obj, bytes):
                                    obj_size = len(media_obj)
                                    if obj_size > 52_428_800:
                                        print(f"   🗑 Исключены raw bytes (>50MB: {obj_size/1024/1024:.2f} MB)")
                                        should_skip = True
                                    elif obj_size > 10_485_760:
                                        if item.get('type') == 'photo':
                                            item['type'] = 'document'
                                if should_skip:
                                    continue
                                if isinstance(media_obj, str) and media_obj.startswith('http'):
                                    try:
                                        async with head_session.head(media_obj, timeout=3) as resp:
                                            size = int(resp.headers.get('Content-Length', 0))
                                            if size > 52_428_800:
                                                print(f"   🗑 Исключена жирная ссылка (>50MB): {size/1024/1024:.2f} MB")
                                                continue
                                            elif size > 10_485_760:
                                                if item.get('type') == 'photo':
                                                    item['type'] = 'document'
                                    except Exception as head_err:
                                        runtime_logger.debug(f"HEAD check failed for {media_obj}: {head_err}")
                                clean_media_list.append(item)
                        if not clean_media_list:
                            runtime_logger.warning(f"⚠️ [Anti-Fat] All media in post #{self.post_num} too big. Falling back to text.")
                            self.media_group_fallback_to_text = True
                            return await _send_text_fallback("all_media_too_big")
                        current_content['media'] = clean_media_list
                        await asyncio.sleep(0.5)
                        continue
                    else:
                        runtime_logger.warning(f"⚠️ [Anti-Fat] Single media in post #{self.post_num} too big (>50MB). Falling back to text.")
                        return await _send_text_fallback("file_too_big")
                if "unauthorized" in err_low or "bot token is invalid" in err_low or "token is invalid" in err_low:
                    runtime_logger.critical(
                        f"🚨 [FATAL_TOKEN_ERROR] Telegram API 401 Unauthorized on '{self.board_id}'. Bot token is revoked or invalid!"
                    )
                    return "FATAL_ERROR_STOP"
                if "message to be replied not found" in err_low:
                    reply_to_mid = None
                    continue
                elif "user_is_blocked" in err_low or "chat not found" in err_low or "user not found" in err_low or "bot was blocked by the user" in err_low or "user is deactivated" in err_low or "bot_to_bot" in err_low or "user_bot_to_bot_disabled" in err_low or "group chat was deactivated" in err_low:
                    self.blocked_users.add(uid)
                    raise TelegramForbiddenError(method=e.method, message=e.message)
                elif "flood control" in err_low or "retry after" in err_low:
                    wait_sec = int(re.search(r'\d+', e.message).group()) if re.search(r'\d+', e.message) else 15
                    raise TelegramRetryAfter(method=e.method, message=e.message, retry_after=wait_sec)
                elif any(k in err_low for k in ("voice_messages_forbidden", "voices_forbidden", "voice_messages_restricted")):
                    runtime_logger.info(f"ℹ️ User {uid} has voice messages forbidden ({e.message}). Delivering text fallback.")
                    return await _send_text_fallback("voice_messages_forbidden")
                elif any(k in err_low for k in ("video_notes_forbidden", "video_note_forbidden", "video_notes_restricted", "can't send video note")):
                    runtime_logger.info(f"ℹ️ User {uid} has video notes forbidden ({e.message}). Delivering text fallback.")
                    return await _send_text_fallback("video_notes_forbidden")
                elif any(k in err_low for k in ("stickers_forbidden", "sticker_forbidden", "can't send sticker", "can't send stickers")):
                    runtime_logger.info(f"ℹ️ User {uid} has stickers forbidden ({e.message}). Delivering text fallback.")
                    return await _send_text_fallback("stickers_forbidden")
                elif any(bad_id_str in err_low for bad_id_str in [
                    "wrong remote file identifier", "unserialize", "wrong padding",
                    "invalid file_id", "wrong file identifier", "media_file_invalid",
                    "media_empty", "file_parts_invalid", "media_type_invalid",
                    "file_id_invalid", "wrong type of the web page content",
                    "failed to get http url content", "can't use file of type",
                    "webpage_media_empty", "webpage_curl_failed", "image_process_failed"
                ]):
                    try:
                        def _extract_uploaded_fid(msg_obj):
                            if not msg_obj:
                                return None
                            for attr, is_list in (
                                ("photo", True), ("video", False), ("animation", False),
                                ("document", False), ("audio", False), ("voice", False),
                            ):
                                val = getattr(msg_obj, attr, None)
                                if not val:
                                    continue
                                if is_list and isinstance(val, (list, tuple)) and val:
                                    fid_cand = getattr(val[-1], "file_id", None)
                                    if isinstance(fid_cand, str) and fid_cand:
                                        return fid_cand
                                elif not is_list:
                                    fid_cand = getattr(val, "file_id", None)
                                    if isinstance(fid_cand, str) and fid_cand:
                                        return fid_cand
                            return None

                        fid = current_content.get("file_id") or current_content.get("image_url")
                        banner_fname = current_content.get("banner_filename")
                        if isinstance(fid, str) and fid.strip().startswith("<"):
                            runtime_logger.warning(f"⚠️ [BROKEN_FILE_ID] Rejecting pseudo-string object in file_id: '{fid[:40]}'")
                            fid = None
                            current_content["file_id"] = None
                            if isinstance(send_content, dict):
                                send_content["file_id"] = None

                        fb = None
                        need_retry_with_cached = False
                        async with self._media_heal_lock:
                            # 1) Если другой таск в волне уже вылечил file_id или сохранил mirror — просто берём его
                            if isinstance(fid, str) and fid in self._healed_media_cache:
                                healed_fid = self._healed_media_cache[fid]
                                current_content["original_file_id"] = fid
                                current_content["file_id"] = healed_fid
                                current_content.pop("image_bytes", None)
                                need_retry_with_cached = True
                            elif (
                                isinstance(self.content.get("file_id"), str)
                                and self.content.get("file_id")
                                and self.content.get("file_id") != fid
                                and self.content.get("file_id") not in self._failed_media_ids
                            ):
                                current_content["original_file_id"] = fid
                                current_content["file_id"] = self.content["file_id"]
                                current_content.pop("image_bytes", None)
                                need_retry_with_cached = True
                            elif isinstance(fid, str):
                                mirrored_fid = await self._lookup_bot_mirror(fid)
                                if mirrored_fid:
                                    self._healed_media_cache[fid] = mirrored_fid
                                    current_content["original_file_id"] = fid
                                    current_content["file_id"] = mirrored_fid
                                    self.content["file_id"] = mirrored_fid
                                    self.content_for_common["file_id"] = mirrored_fid
                                    need_retry_with_cached = True

                            if not need_retry_with_cached:
                                fb = getattr(self, '_broadcast_downloaded_fb', None)
                                if not fb and isinstance(current_content.get("voice_bytes"), (bytes, bytearray)) and current_content["voice_bytes"]:
                                    fb = current_content["voice_bytes"]
                                if not fb and isinstance(current_content.get("image_bytes"), (bytes, bytearray)):
                                    fb = current_content["image_bytes"]
                                if not fb and current_content.get("file_path") and isinstance(current_content.get("file_path"), str) and os.path.isfile(current_content["file_path"]):
                                    try:
                                        def _read_fp_fb(p: str) -> bytes:
                                            with open(p, "rb") as f:
                                                return f.read()
                                        fb = await asyncio.to_thread(_read_fp_fb, current_content["file_path"])
                                        if fb:
                                            self._broadcast_downloaded_fb = fb
                                    except Exception as fpe:
                                        runtime_logger.warning("Error reading file_path in fallback: %s", fpe)

                                if fid and not fb and not getattr(self, '_broadcast_media_download_failed', False) and fid not in self._failed_media_ids:
                                    runtime_logger.warning(f"⚠️ [BROKEN_FILE_ID/MEDIA_INVALID] Auto-downloading media buffer for user {uid}: {e}")
                                    fb, _ = await self._download_media_bytes_resilient(fid, banner_filename=banner_fname)
                                    if fb:
                                        self._broadcast_downloaded_fb = fb
                                        current_content["image_bytes"] = fb
                                        if isinstance(send_content, dict):
                                            send_content["image_bytes"] = fb
                                        if hasattr(self, 'content_for_common') and isinstance(self.content_for_common, dict):
                                            self.content_for_common["image_bytes"] = fb
                                        if hasattr(self, 'content') and isinstance(self.content, dict):
                                            self.content["image_bytes"] = fb
                                    else:
                                        self._broadcast_media_download_failed = True
                                        self._failed_media_ids.add(fid)
                                        current_content["file_id"] = None
                                        if isinstance(send_content, dict):
                                            send_content["file_id"] = None
                                        if hasattr(self, 'content_for_common') and isinstance(self.content_for_common, dict):
                                            self.content_for_common["file_id"] = None
                                        if hasattr(self, 'content') and isinstance(self.content, dict):
                                            self.content["file_id"] = None

                        if need_retry_with_cached:
                            continue

                        if fb:
                            ct = str(current_content.get("type") or "").split('.')[-1].lower()
                            if ct == 'document' and has_spoiler and current_content.get("is_nsfw") and current_content.get("is_collage"):
                                return await _send_plain_media_fallback("nsfw_collage_spoiler_guard")
                            ext = "jpg" if ct == "photo" else ("mp4" if ct in ["video", "animation"] else ("ogg" if ct == "voice" else ("png" if ct == "document" else "dat")))
                            heal_fname = current_content.get("filename") or banner_fname or f"media.{ext}"
                            file_source = BufferedInputFile(fb, filename=heal_fname)
                            send_method = getattr(self.bot_instance, f"send_{ct}")
                            old_fid_for_mirror = current_content.get("original_file_id") or fid
                            if old_fid_for_mirror:
                                self._failed_media_ids.add(old_fid_for_mirror)

                            async def _commit_new_fid(new_fid_val: str | None, new_thumb_val: str | None = None) -> None:
                                if not new_fid_val:
                                    return
                                async with self._media_heal_lock:
                                    self._broadcast_downloaded_fb = None
                                    current_content['file_id'] = new_fid_val
                                    current_content.pop('image_bytes', None)
                                    if isinstance(send_content, dict):
                                        send_content['file_id'] = new_fid_val
                                        send_content.pop('image_bytes', None)
                                    if hasattr(self, 'content_for_common') and isinstance(self.content_for_common, dict):
                                        self.content_for_common['file_id'] = new_fid_val
                                        self.content_for_common.pop('image_bytes', None)
                                    if hasattr(self, 'content') and isinstance(self.content, dict):
                                        self.content['file_id'] = new_fid_val
                                        self.content.pop('image_bytes', None)
                                await self._record_healed_file_id(
                                    old_fid_for_mirror,
                                    new_fid_val,
                                    banner_fname,
                                    new_thumb_fid=new_thumb_val,
                                )
                                if self.post_num:
                                    try:
                                        async with storage_lock:
                                            if self.post_num in messages_storage and isinstance(messages_storage[self.post_num], dict):
                                                messages_storage[self.post_num]['file_id'] = new_fid_val
                                                pcontent = messages_storage[self.post_num].get('content')
                                                if isinstance(pcontent, dict):
                                                    pcontent['file_id'] = new_fid_val
                                                    pcontent.pop('image_bytes', None)
                                    except Exception:
                                        pass

                            if get_telegram_utf16_len(full_text) <= 1024:
                                common_kwargs['caption'] = full_text
                                common_kwargs['parse_mode'] = "HTML"
                                common_kwargs[ct] = file_source
                                res = await send_method(**common_kwargs)
                                self.stats['success'] += 1
                                healed_fid_val, healed_thumb_val = _extract_msg_file_and_thumb(res)
                                await _commit_new_fid(healed_fid_val, healed_thumb_val)
                                return res
                            else:
                                common_kwargs[ct] = file_source
                                media_msg = await send_method(**common_kwargs)
                                healed_fid_val, healed_thumb_val = _extract_msg_file_and_thumb(media_msg)
                                await _commit_new_fid(healed_fid_val, healed_thumb_val)
                                text_parts = split_text(full_text, 4096)
                                sent_text_msgs = []
                                reply_anchor = getattr(media_msg, "message_id", None)
                                for part in text_parts:
                                    try:
                                        txt_m = await self.bot_instance.send_message(
                                            chat_id=uid, text=part, parse_mode="HTML",
                                            reply_to_message_id=reply_anchor,
                                            disable_notification=is_sage,
                                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                                            request_timeout=request_timeout,
                                        )
                                    except TelegramBadRequest as part_err:
                                        if "message to be replied not found" in part_err.message.lower() and reply_anchor:
                                            reply_anchor = None
                                            txt_m = await self.bot_instance.send_message(
                                                chat_id=uid, text=part, parse_mode="HTML",
                                                reply_to_message_id=None,
                                                disable_notification=is_sage,
                                                link_preview_options=LinkPreviewOptions(is_disabled=True),
                                                request_timeout=request_timeout,
                                            )
                                        else:
                                            raise
                                    if txt_m:
                                        sent_text_msgs.append(txt_m)
                                self.stats['success'] += 1
                                return [media_msg] + sent_text_msgs
                    except Exception as dl_err:
                        runtime_logger.warning(f"⚠️ Buffer download fallback failed: {dl_err}")
                    return await _send_plain_media_fallback("bad_file_id")
                else:
                    runtime_logger.warning(f"⚠️ BadRequest отправки user {uid}: {e}. Attempting plain fallback...")
                    fb_res = await _send_plain_media_fallback("bad_request")
                    if fb_res:
                        return fb_res
                    runtime_logger.warning(f"⚠️ [ULTIMATE_FALLBACK] User {uid} plain media fallback failed. Sending plain text to preserve post #{self.post_num}.")
                    return await _send_plain_text_parts("bad_request_ultimate_fallback")
            except TelegramForbiddenError:
                raise
            except TelegramRetryAfter:
                raise
            except TelegramServerError as srv_err:
                if attempt < max_attempts - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                self.stats['errors'] += 1
                runtime_logger.warning(f"⚠️ Telegram server error in _send_one for user {uid}: {srv_err}")
                return None
            except (aiohttp.ClientConnectorError, TelegramNetworkError, asyncio.TimeoutError):
                self.stats['timeouts'] += 1
                return None
            except (ConnectionResetError, OSError) as net_err:
                if attempt < min(2, max_attempts - 1):
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                self.stats['timeouts'] += 1
                runtime_logger.warning(
                    f"⚠️ Connection reset/OS error in _send_one for user {uid}: {type(net_err).__name__}: {net_err}"
                )
                return None
            except (aiohttp.ServerDisconnectedError, aiohttp.ClientPayloadError):
                self.stats['ghosts'] += 1
                return None
            except asyncio.CancelledError:
                raise
            except Exception as e:
                err_s = str(e).lower()
                if "unauthorized" in err_s or "bot token is invalid" in err_s or "token is invalid" in err_s:
                    runtime_logger.critical(
                        f"🚨 [FATAL_TOKEN_ERROR] Telegram API 401 Unauthorized on '{self.board_id}'. Bot token is revoked or invalid!"
                    )
                    return "FATAL_ERROR_STOP"
                if "flood" in err_s or "retry after" in err_s:
                    wait_m = re.search(r'\d+', str(e))
                    wait_s = int(wait_m.group()) if wait_m else 15
                    raise TelegramRetryAfter(method="send", message=str(e), retry_after=wait_s)
                runtime_logger.error(f"Unexpected error in _send_one for user {uid}: {e}", exc_info=True)
                self.stats['errors'] += 1
                return None
        return None


async def send_message_to_users(config: shared_state.BroadcastConfig) -> list:
    """
    Оптимизированная функция массовой рассылки.
    Сложность снижена с O(N*M) до O(N + M) за счет выноса форматирования.
    ВКЛЮЧЕНА ЗАЩИТА ОТ ДУБЛЕЙ (SMART RETRY) И ЛОГИРОВАНИЕ.
    Рассылка с Smart Retry.
    verbose=False -> тихий режим (для отправки автору).
    verbose=True -> пишет отчет в консоль (для массовой).
    """
    broadcaster = MessageBroadcaster(config)
    return await broadcaster.broadcast()
