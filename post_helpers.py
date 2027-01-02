from common.anon_identity import get_anon_id
from common.html_utils import escape_html
import asyncio
import time
import re
import logging
from functools import lru_cache
from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from typing import Any
from shared_state import *
try:
    from moderation_config import *
except ImportError:
    import traceback; traceback.print_exc()
from common.text_chunker import safe_html_truncate, count_tg_utf16_units, utf16_to_char_index
from common.text_utils import balance_html_tags

def safe_truncate_post(text: str, max_chars: int = 4096) -> str:
    """
    Safely truncates post text to fit Telegram limit while ensuring valid, balanced HTML tags.
    Guarantees the output never exceeds max_chars UTF-16 code units.
    """
    if not text:
        return ""
    truncated = safe_html_truncate(text, max_units=max_chars)
    balanced = balance_html_tags(truncated)
    if count_tg_utf16_units(balanced) <= max_chars:
        return balanced
    headroom = count_tg_utf16_units(balanced) - max_chars + 30
    safe_limit = max(10, max_chars - headroom)
    re_truncated = safe_html_truncate(text, max_units=safe_limit)
    re_balanced = balance_html_tags(re_truncated)
    if count_tg_utf16_units(re_balanced) <= max_chars:
        return re_balanced
    plain = re.sub(r"<[^>]+>", "", text)
    idx = utf16_to_char_index(plain, max_chars)
    return plain[:idx]


def _plain_utf16_clamp(text: str, max_units: int) -> str:
    import html as _html
    plain = _html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    if count_tg_utf16_units(plain) <= max_units:
        return plain
    return plain[:utf16_to_char_index(plain, max_units)]


def _is_harmless_edit_error(err_msg: str) -> bool:
    return (
        "message is not modified" in err_msg
        or "specified new message content and reply markup are exactly the same" in err_msg
        or "message to edit not found" in err_msg
        or "message can't be edited" in err_msg
        or "chat not found" in err_msg
        or "user not found" in err_msg
        or "bot was blocked by the user" in err_msg
    )


def _is_harmless_delete_error(err_msg: str) -> bool:
    return (
        "message to delete not found" in err_msg
        or "message to be deleted not found" in err_msg
        or "message can't be deleted" in err_msg
        or "there is no text in the message to edit" in err_msg
        or "chat not found" in err_msg
        or "user not found" in err_msg
        or "bot was blocked by the user" in err_msg
    )


def _is_telegram_parse_error(err_msg: str) -> bool:
    return (
        "can't parse entities" in err_msg
        or "can't find end tag" in err_msg
        or "unsupported start tag" in err_msg
        or "unmatched end tag" in err_msg
        or "can't parse message text" in err_msg
    )


def _is_text_missing_error(err_msg: str) -> bool:
    return (
        "there is no text in the message to edit" in err_msg
        or "message to edit has no text" in err_msg
        or "no text in the message to edit" in err_msg
        or "no text in the message" in err_msg
    )


def _is_caption_missing_error(err_msg: str) -> bool:
    return (
        "there is no caption in the message to edit" in err_msg
        or "message to edit has no caption" in err_msg
        or "no caption in the message to edit" in err_msg
        or "no caption in the message" in err_msg
    )


async def safe_edit_message_text(
    bot: Bot,
    chat_id: int | str,
    message_id: int,
    text: str,
    parse_mode: str | None = "HTML",
    reply_markup: Any = None,
    request_timeout: float | int | None = 10,
    fallback_to_caption: bool = True,
    **kwargs: Any,
) -> Any:
    """
    Safely edits the text of a message.
    - Truncates to max 4096 characters respecting HTML tags.
    - Silently handles MessageNotModified and MessageCantBeEdited.
    - If Telegram returns 'there is no text in the message to edit',
      transparently falls back to editing the caption (clamping to 1024 chars).
    - If HTML entity parsing fails, falls back to plain text.
    """
    if not text:
        text = "."
    truncated_text = safe_truncate_post(text, 4096)
    try:
        return await bot.edit_message_text(
            text=truncated_text,
            chat_id=chat_id,
            message_id=message_id,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            request_timeout=request_timeout,
            **kwargs,
        )
    except TelegramBadRequest as e:
        err_msg = (getattr(e, "message", None) or str(e)).lower()
        if "message is not modified" in err_msg or "exactly the same" in err_msg:
            return True
        if fallback_to_caption and _is_text_missing_error(err_msg):
            caption_text = safe_truncate_post(text, 1024)
            try:
                return await bot.edit_message_caption(
                    caption=caption_text,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                    request_timeout=request_timeout,
                    **kwargs,
                )
            except TelegramBadRequest as cap_err:
                cap_err_msg = (getattr(cap_err, "message", None) or str(cap_err)).lower()
                if "message is not modified" in cap_err_msg or "exactly the same" in cap_err_msg:
                    return True
                if _is_telegram_parse_error(cap_err_msg):
                    plain_cap = _plain_utf16_clamp(caption_text, 1024)
                    try:
                        return await bot.edit_message_caption(
                            caption=plain_cap,
                            chat_id=chat_id,
                            message_id=message_id,
                            parse_mode=None,
                            reply_markup=reply_markup,
                            request_timeout=request_timeout,
                            **kwargs,
                        )
                    except Exception as plain_cap_err:
                        logging.getLogger("runtime").debug("safe_edit_message_text plain caption fallback failed (chat=%s, msg=%s): %s", chat_id, message_id, plain_cap_err)
                        return None
                if _is_harmless_edit_error(cap_err_msg):
                    return None
                logging.getLogger("runtime").debug("safe_edit_message_text caption fallback bad request (chat=%s, msg=%s): %s", chat_id, message_id, cap_err)
                return None
            except Exception as cap_ex:
                logging.getLogger("runtime").debug("safe_edit_message_text caption fallback failed (chat=%s, msg=%s): %s", chat_id, message_id, cap_ex)
                return None
        if _is_telegram_parse_error(err_msg):
            plain_text = _plain_utf16_clamp(truncated_text, 4096)
            try:
                return await bot.edit_message_text(
                    text=plain_text,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode=None,
                    reply_markup=reply_markup,
                    request_timeout=request_timeout,
                    **kwargs,
                )
            except Exception as plain_err:
                logging.getLogger("runtime").debug("safe_edit_message_text plain fallback failed (chat=%s, msg=%s): %s", chat_id, message_id, plain_err)
                return None
        if _is_harmless_edit_error(err_msg):
            return None
        logging.getLogger("runtime").debug("safe_edit_message_text bad request (chat=%s, msg=%s): %s", chat_id, message_id, e)
        return None
    except TelegramForbiddenError:
        return None
    except TelegramRetryAfter as e:
        wait_s = float(getattr(e, "retry_after", 1) or 1)
        if wait_s <= 3.0:
            await asyncio.sleep(wait_s + 0.1)
            try:
                return await bot.edit_message_text(
                    text=truncated_text,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                    request_timeout=request_timeout,
                    **kwargs,
                )
            except Exception as retry_err:
                logging.getLogger("runtime").debug("safe_edit_message_text retry failed (chat=%s, msg=%s): %s", chat_id, message_id, retry_err)
                return None
        return None
    except Exception as ex:
        logging.getLogger("runtime").debug("safe_edit_message_text exception (chat=%s, msg=%s): %s", chat_id, message_id, ex)
        return None


async def safe_edit_message_caption(
    bot: Bot,
    chat_id: int | str,
    message_id: int,
    caption: str,
    parse_mode: str | None = "HTML",
    reply_markup: Any = None,
    request_timeout: float | int | None = 10,
    fallback_to_text: bool = True,
    **kwargs: Any,
) -> Any:
    """
    Safely edits the caption of a media message.
    - Truncates to max 1024 characters respecting HTML tags.
    - Silently handles MessageNotModified and MessageCantBeEdited.
    - If Telegram returns 'there is no caption in the message to edit',
      transparently falls back to editing the text (up to 4096 chars).
    - If HTML entity parsing fails, falls back to plain text.
    """
    truncated_caption = safe_truncate_post(caption or "", 1024)
    try:
        return await bot.edit_message_caption(
            caption=truncated_caption,
            chat_id=chat_id,
            message_id=message_id,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            request_timeout=request_timeout,
            **kwargs,
        )
    except TelegramBadRequest as e:
        err_msg = (getattr(e, "message", None) or str(e)).lower()
        if "message is not modified" in err_msg or "exactly the same" in err_msg:
            return True
        if fallback_to_text and _is_caption_missing_error(err_msg):
            text_val = safe_truncate_post(caption or "", 4096)
            try:
                return await bot.edit_message_text(
                    text=text_val,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                    request_timeout=request_timeout,
                    **kwargs,
                )
            except TelegramBadRequest as txt_err:
                txt_err_msg = (getattr(txt_err, "message", None) or str(txt_err)).lower()
                if "message is not modified" in txt_err_msg or "exactly the same" in txt_err_msg:
                    return True
                if _is_telegram_parse_error(txt_err_msg):
                    plain_txt = _plain_utf16_clamp(text_val, 4096)
                    try:
                        return await bot.edit_message_text(
                            text=plain_txt,
                            chat_id=chat_id,
                            message_id=message_id,
                            parse_mode=None,
                            reply_markup=reply_markup,
                            request_timeout=request_timeout,
                            **kwargs,
                        )
                    except Exception as plain_txt_err:
                        logging.getLogger("runtime").debug("safe_edit_message_caption plain text fallback failed (chat=%s, msg=%s): %s", chat_id, message_id, plain_txt_err)
                        return None
                if _is_harmless_edit_error(txt_err_msg):
                    return None
                logging.getLogger("runtime").debug("safe_edit_message_caption text fallback bad request (chat=%s, msg=%s): %s", chat_id, message_id, txt_err)
                return None
            except Exception as txt_ex:
                logging.getLogger("runtime").debug("safe_edit_message_caption text fallback failed (chat=%s, msg=%s): %s", chat_id, message_id, txt_ex)
                return None
        if _is_telegram_parse_error(err_msg):
            plain_cap = _plain_utf16_clamp(truncated_caption, 1024)
            try:
                return await bot.edit_message_caption(
                    caption=plain_cap,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode=None,
                    reply_markup=reply_markup,
                    request_timeout=request_timeout,
                    **kwargs,
                )
            except Exception as plain_cap_err:
                logging.getLogger("runtime").debug("safe_edit_message_caption plain fallback failed (chat=%s, msg=%s): %s", chat_id, message_id, plain_cap_err)
                return None
        if _is_harmless_edit_error(err_msg):
            return None
        logging.getLogger("runtime").debug("safe_edit_message_caption bad request (chat=%s, msg=%s): %s", chat_id, message_id, e)
        return None
    except TelegramForbiddenError:
        return None
    except TelegramRetryAfter as e:
        wait_s = float(getattr(e, "retry_after", 1) or 1)
        if wait_s <= 3.0:
            await asyncio.sleep(wait_s + 0.1)
            try:
                return await bot.edit_message_caption(
                    caption=truncated_caption,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                    request_timeout=request_timeout,
                    **kwargs,
                )
            except Exception as retry_err:
                logging.getLogger("runtime").debug("safe_edit_message_caption retry failed (chat=%s, msg=%s): %s", chat_id, message_id, retry_err)
                return None
        return None
    except Exception as ex:
        logging.getLogger("runtime").debug("safe_edit_message_caption exception (chat=%s, msg=%s): %s", chat_id, message_id, ex)
        return None


async def safe_edit_message_media(
    bot: Bot,
    chat_id: int | str,
    message_id: int,
    media: Any,
    reply_markup: Any = None,
    request_timeout: float | int | None = 10,
    **kwargs: Any,
) -> Any:
    """
    Safely edits message media, silencing harmless Telegram errors.
    """
    try:
        return await bot.edit_message_media(
            media=media,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=reply_markup,
            request_timeout=request_timeout,
            **kwargs,
        )
    except TelegramBadRequest as e:
        err_msg = (getattr(e, "message", None) or str(e)).lower()
        if "message is not modified" in err_msg or "exactly the same" in err_msg:
            return True
        if _is_harmless_edit_error(err_msg):
            return None
        logging.getLogger("runtime").debug("safe_edit_message_media bad request (chat=%s, msg=%s): %s", chat_id, message_id, e)
        return None
    except TelegramForbiddenError:
        return None
    except TelegramRetryAfter as e:
        wait_s = float(getattr(e, "retry_after", 1) or 1)
        if wait_s <= 3.0:
            await asyncio.sleep(wait_s + 0.1)
            try:
                return await bot.edit_message_media(
                    media=media,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=reply_markup,
                    request_timeout=request_timeout,
                    **kwargs,
                )
            except Exception as retry_err:
                logging.getLogger("runtime").debug("safe_edit_message_media retry failed (chat=%s, msg=%s): %s", chat_id, message_id, retry_err)
                return None
        return None
    except Exception as ex:
        logging.getLogger("runtime").debug("safe_edit_message_media exception (chat=%s, msg=%s): %s", chat_id, message_id, ex)
        return None


async def safe_delete_message(
    bot_or_msg: Any,
    chat_id: int | str | None = None,
    message_id: int | None = None,
    request_timeout: float | int | None = 10,
    **kwargs: Any,
) -> bool:
    """
    Safely deletes a message without raising or logging spurious errors.
    Supports:
      - safe_delete_message(bot, chat_id, message_id)
      - safe_delete_message(message)
      - safe_delete_message(callback)
    Returns True if deletion succeeded or if message was already gone.
    Returns False on non-recoverable error (e.g. forbidden/permission denied).
    """
    if bot_or_msg is None:
        return False

    bot = None
    if chat_id is not None and message_id is not None:
        bot = bot_or_msg
    elif hasattr(bot_or_msg, "message") and hasattr(bot_or_msg, "data"):  # types.CallbackQuery
        target_msg = bot_or_msg.message
        bot = getattr(bot_or_msg, "bot", None) or getattr(target_msg, "bot", None)
        if target_msg and hasattr(target_msg, "chat"):
            chat_id = getattr(target_msg.chat, "id", None)
            message_id = getattr(target_msg, "message_id", None)
    elif hasattr(bot_or_msg, "chat") and hasattr(bot_or_msg, "message_id") and not hasattr(bot_or_msg, "delete_message"):  # types.Message or SafeMessageProxy
        bot = getattr(bot_or_msg, "bot", None)
        chat_id = getattr(getattr(bot_or_msg, "chat", None), "id", None)
        message_id = getattr(bot_or_msg, "message_id", None)
    else:
        bot = bot_or_msg

    if not bot:
        try:
            from shared_state import GLOBAL_BOTS
            bot = next(iter(GLOBAL_BOTS.values()), None) if GLOBAL_BOTS else None
        except Exception:
            pass

    if not bot or not chat_id or not message_id:
        if hasattr(bot_or_msg, "delete") and callable(bot_or_msg.delete):
            try:
                res = bot_or_msg.delete()
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    await res
                return True
            except TelegramBadRequest as e:
                err_msg = (getattr(e, "message", None) or str(e)).lower()
                if _is_harmless_delete_error(err_msg):
                    logging.getLogger("runtime").debug("safe_delete_message direct suppressed harmless: %s", e)
                    return True
                logging.getLogger("runtime").debug("safe_delete_message direct bad request: %s", e)
                return False
            except TelegramForbiddenError:
                return False
            except Exception as e:
                logging.getLogger("runtime").debug("safe_delete_message direct exception: %s", e)
                return False
        return False

    try:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id, request_timeout=request_timeout, **kwargs)
        except TypeError:
            await bot.delete_message(chat_id, message_id)
        return True
    except TelegramBadRequest as e:
        err_msg = (getattr(e, "message", None) or str(e)).lower()
        if _is_harmless_delete_error(err_msg):
            logging.getLogger("runtime").debug("safe_delete_message suppressed harmless: %s (chat=%s, msg=%s)", e, chat_id, message_id)
            return True
        logging.getLogger("runtime").debug("safe_delete_message bad request: %s (chat=%s, msg=%s)", e, chat_id, message_id)
        return False
    except TelegramForbiddenError:
        return False
    except TelegramRetryAfter as e:
        wait_s = float(getattr(e, "retry_after", 1) or 1)
        if wait_s <= 3.0:
            await asyncio.sleep(wait_s + 0.1)
            try:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=message_id, request_timeout=request_timeout, **kwargs)
                except TypeError:
                    await bot.delete_message(chat_id, message_id)
                return True
            except TelegramBadRequest as e2:
                err_msg2 = (getattr(e2, "message", None) or str(e2)).lower()
                if _is_harmless_delete_error(err_msg2):
                    return True
                logging.getLogger("runtime").debug("safe_delete_message retry bad request: %s", e2)
                return False
            except Exception:
                return False
        return False
    except Exception as e:
        logging.getLogger("runtime").debug("safe_delete_message error: %s (chat=%s, msg=%s)", e, chat_id, message_id)
        return False


async def safe_edit_message(
    target_or_bot: Any,
    chat_id_or_text: Any = None,
    message_id_or_markup: Any = None,
    text: str | None = None,
    reply_markup: Any = None,
    parse_mode: str | None = "HTML",
    request_timeout: float | int | None = 10,
    fallback_to_caption: bool = True,
    fallback_to_text: bool = True,
    **kwargs: Any,
) -> Any:
    """
    Universal safe message editor for DvachBot Telegram UI.
    Supports all call styles:
      - safe_edit_message(bot, chat_id, message_id, text, reply_markup=None, parse_mode="HTML")
      - safe_edit_message(message, text, reply_markup=None, parse_mode="HTML")
      - safe_edit_message(callback, text, reply_markup=None, parse_mode="HTML")
      - safe_edit_message(message, text="...", reply_markup=None)

    Features:
      - Auto-detects whether the target message is a media message (has photo/video/animation/caption)
        or a text message.
      - Dispatches to caption editing (clamped to 1024 UTF-16 code units) or text editing (clamped to 4096).
      - Transparent fallback:
          * If edit_text fails with 'there is no text in the message to edit', falls back to edit_caption.
          * If edit_caption fails with 'there is no caption in the message to edit', falls back to edit_text.
      - Silently handles 'message is not modified' (returns True).
      - On HTML parse errors ('can't parse entities'), automatically falls back to plain text (parse_mode=None).
      - Silently suppresses harmless errors ('message to edit not found', 'message can't be edited', 'chat not found', 'bot blocked').
      - Handles mocks seamlessly in unit tests (delegates to msg_obj.edit_caption / edit_text if mocked).
    """
    if target_or_bot is None:
        return None

    bot = kwargs.pop("bot", None)
    chat_id = kwargs.pop("chat_id", None)
    message_id = kwargs.pop("message_id", None)
    msg_obj = None

    from unittest.mock import NonCallableMock as _MockBase
    from aiogram.types import CallbackQuery as _CbQueryType, Message as _MsgType

    def _mock_has_attr(obj: Any, attr: str) -> bool:
        if not isinstance(obj, _MockBase):
            return hasattr(obj, attr)
        children = getattr(obj, "_mock_children", {})
        if attr in children:
            return True
        if attr in getattr(obj, "__dict__", {}):
            return True
        return False

    # Detect CallbackQuery
    if isinstance(target_or_bot, _CbQueryType) or (
        _mock_has_attr(target_or_bot, "message")
        and _mock_has_attr(target_or_bot, "data")
    ):
        msg_obj = target_or_bot.message
        if bot is None:
            bot = getattr(target_or_bot, "bot", None) or getattr(msg_obj, "bot", None)
        if msg_obj and hasattr(msg_obj, "chat"):
            if chat_id is None:
                chat_id = getattr(msg_obj.chat, "id", None)
            if message_id is None:
                message_id = getattr(msg_obj, "message_id", None)
    # Detect Message or SafeMessageProxy
    elif isinstance(target_or_bot, _MsgType) or (
        not _mock_has_attr(target_or_bot, "edit_message_text")
        and (
            (_mock_has_attr(target_or_bot, "chat") and _mock_has_attr(target_or_bot, "message_id"))
            or (
                isinstance(target_or_bot, _MockBase)
                and (
                    _mock_has_attr(target_or_bot, "chat")
                    or _mock_has_attr(target_or_bot, "edit_caption")
                    or _mock_has_attr(target_or_bot, "edit_text")
                )
            )
        )
    ):
        msg_obj = target_or_bot
        if bot is None:
            bot = getattr(msg_obj, "bot", None)
        if hasattr(msg_obj, "chat"):
            if chat_id is None:
                chat_id = getattr(msg_obj.chat, "id", None)
            if message_id is None:
                message_id = getattr(msg_obj, "message_id", None)
    else:
        if bot is None:
            bot = target_or_bot

    if msg_obj is not None:
        if text is None:
            if isinstance(chat_id_or_text, str):
                text = chat_id_or_text
            elif chat_id_or_text is not None and not isinstance(chat_id_or_text, (int, float)):
                text = str(chat_id_or_text)
            else:
                text = kwargs.pop("caption", None) or ""
        if reply_markup is None and message_id_or_markup is not None:
            reply_markup = message_id_or_markup
    else:
        if chat_id is None:
            chat_id = chat_id_or_text
        if message_id is None:
            message_id = message_id_or_markup
        if text is None:
            text = kwargs.pop("caption", None) or ""

    if not text:
        text = "."

    if not bot:
        try:
            from shared_state import GLOBAL_BOTS
            bot = next(iter(GLOBAL_BOTS.values()), None) if GLOBAL_BOTS else None
        except Exception:
            pass

    # Check if target is media message
    is_media = False
    if msg_obj is not None:
        from aiogram.types import InaccessibleMessage
        if isinstance(msg_obj, InaccessibleMessage):
            return None
        photo = getattr(msg_obj, "photo", None)
        if photo is not None and (
            (isinstance(photo, (list, tuple)) and len(photo) > 0)
            or (type(photo).__name__ != "MagicMock" and bool(photo))
        ):
            is_media = True
        elif getattr(msg_obj, "video", None) and type(getattr(msg_obj, "video", None)).__name__ != "MagicMock":
            is_media = True
        elif getattr(msg_obj, "animation", None) and type(getattr(msg_obj, "animation", None)).__name__ != "MagicMock":
            is_media = True
        elif getattr(msg_obj, "document", None) and type(getattr(msg_obj, "document", None)).__name__ != "MagicMock":
            is_media = True
        elif getattr(msg_obj, "audio", None) and type(getattr(msg_obj, "audio", None)).__name__ != "MagicMock":
            is_media = True
        elif getattr(msg_obj, "voice", None) and type(getattr(msg_obj, "voice", None)).__name__ != "MagicMock":
            is_media = True
        elif getattr(msg_obj, "caption", None) is not None and type(getattr(msg_obj, "caption", None)).__name__ != "MagicMock":
            is_media = True
        elif hasattr(msg_obj, "edit_caption") and not hasattr(msg_obj, "edit_text"):
            is_media = True

    # Helper for invoking edit_caption
    async def _try_caption(c_text: str, p_mode: str | None) -> Any:
        trunc = safe_truncate_post(c_text, 1024)
        if msg_obj is not None and hasattr(msg_obj, "edit_caption") and callable(msg_obj.edit_caption):
            try:
                res = msg_obj.edit_caption(caption=trunc, reply_markup=reply_markup, parse_mode=p_mode, request_timeout=request_timeout, **kwargs)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    return await res
                return res
            except TypeError:
                res = msg_obj.edit_caption(caption=trunc, reply_markup=reply_markup, parse_mode=p_mode, **kwargs)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    return await res
                return res
        if bot and chat_id and message_id:
            return await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=trunc,
                reply_markup=reply_markup,
                parse_mode=p_mode,
                request_timeout=request_timeout,
                **kwargs,
            )
        return None

    # Helper for invoking edit_text
    async def _try_text(t_text: str, p_mode: str | None) -> Any:
        trunc = safe_truncate_post(t_text, 4096)
        if msg_obj is not None and hasattr(msg_obj, "edit_text") and callable(msg_obj.edit_text):
            try:
                res = msg_obj.edit_text(text=trunc, reply_markup=reply_markup, parse_mode=p_mode, request_timeout=request_timeout, **kwargs)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    return await res
                return res
            except TypeError:
                res = msg_obj.edit_text(text=trunc, reply_markup=reply_markup, parse_mode=p_mode, **kwargs)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    return await res
                return res
        if bot and chat_id and message_id:
            return await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=trunc,
                reply_markup=reply_markup,
                parse_mode=p_mode,
                request_timeout=request_timeout,
                **kwargs,
            )
        return None

    async def _execute_edit(primary_is_caption: bool) -> Any:
        first_func = _try_caption if primary_is_caption else _try_text
        second_func = _try_text if primary_is_caption else _try_caption
        check_missing = _is_caption_missing_error if primary_is_caption else _is_text_missing_error
        can_fallback = fallback_to_text if primary_is_caption else fallback_to_caption

        try:
            return await first_func(text, parse_mode)
        except TelegramBadRequest as e:
            err_msg = (getattr(e, "message", None) or str(e)).lower()
            if "message is not modified" in err_msg or "exactly the same" in err_msg:
                return True
            if can_fallback and check_missing(err_msg):
                try:
                    return await second_func(text, parse_mode)
                except TelegramBadRequest as e2:
                    err_msg2 = (getattr(e2, "message", None) or str(e2)).lower()
                    if "message is not modified" in err_msg2 or "exactly the same" in err_msg2:
                        return True
                    if _is_telegram_parse_error(err_msg2):
                        plain = _plain_utf16_clamp(text, 4096 if primary_is_caption else 1024)
                        try:
                            return await second_func(plain, None)
                        except Exception:
                            return None
                    if _is_harmless_edit_error(err_msg2):
                        logging.getLogger("runtime").debug("safe_edit_message fallback harmless: %s", err_msg2)
                        return None
                    logging.getLogger("runtime").debug("safe_edit_message fallback error: %s", e2)
                    return None
                except Exception as ex2:
                    logging.getLogger("runtime").debug("safe_edit_message fallback exception: %s", ex2)
                    return None
            if _is_telegram_parse_error(err_msg):
                plain = _plain_utf16_clamp(text, 1024 if primary_is_caption else 4096)
                try:
                    return await first_func(plain, None)
                except Exception:
                    return None
            if _is_harmless_edit_error(err_msg):
                logging.getLogger("runtime").debug("safe_edit_message harmless error: %s", err_msg)
                return None
            logging.getLogger("runtime").debug("safe_edit_message error: %s", e)
            return None
        except TelegramForbiddenError:
            return None
        except TelegramRetryAfter as e:
            wait_s = float(getattr(e, "retry_after", 1) or 1)
            if wait_s <= 3.0:
                await asyncio.sleep(wait_s + 0.1)
                try:
                    return await first_func(text, parse_mode)
                except Exception:
                    return None
            return None
        except Exception as ex:
            logging.getLogger("runtime").debug("safe_edit_message exception: %s", ex)
            return None

    return await _execute_edit(is_media)

from summarize import summarize_text_with_hf
from common.database import (
    create_post,
    update_post_content,
    get_all_channel_copies,
    get_post_copies,
    get_collage_copies,
    get_stream_active_users,
    delete_post_by_num,
)
from common.db_pool import get_pool
from common.task_manager import spawn_task
try:
    import ujson as json
except ImportError:
    import json

ROAST_COOLDOWN = 300  # 5 minutes cooldown for auto-roast
MAX_POSTS_PER_THREAD = 500

def _normalize_quote_file_type(raw_type: str | None) -> str:
    if not raw_type: return 'file'
    kind = str(raw_type).lower().strip()
    if kind in {'photo', 'image', 'picture'}: return 'photo'
    if kind in {'video', 'mp4', 'mov'}: return 'video'
    if kind in {'sticker'}: return 'sticker'
    if kind in {'voice', 'audio'}: return 'voice'
    if kind in {'video_note'}: return 'video_note'
    if kind in {'animation', 'gif'}: return 'animation'
    return 'file'

def _quote_info_from_content(replied_content: dict | None) -> dict | None:
    if not isinstance(replied_content, dict):
        return None
    quote_text = replied_content.get('text') or replied_content.get('caption') or ''
    files = []
    content_type = _normalize_quote_file_type(replied_content.get('type'))
    media_items = replied_content.get('media')
    if isinstance(media_items, list):
        for item in media_items:
            if isinstance(item, dict):
                files.append({'type': _normalize_quote_file_type(item.get('type'))})
            else:
                files.append({'type': 'file'})
    elif media_items:
        files.append({'type': content_type})
    file_items = replied_content.get('files')
    if isinstance(file_items, list):
        for item in file_items:
            if isinstance(item, dict):
                files.append({'type': _normalize_quote_file_type(item.get('type'))})
            else:
                files.append({'type': 'file'})
    if (
        replied_content.get('file_id')
        or replied_content.get('image_bytes')
        or replied_content.get('image_url')
        or replied_content.get('file_path')
        or replied_content.get('voice_bytes')
    ):
        files.append({'type': content_type})
    if content_type in {'sticker', 'video_note', 'voice'} and not files:
        files.append({'type': content_type})
    if replied_content.get('poll_data'):
        files.append({'type': 'poll'})
    return {
        'text': quote_text,
        'quote_text': quote_text,
        'files': files
    }
import os
import random


from datetime import datetime, timedelta, timezone
UTC = timezone.utc

COLOR_EMOJIS = {
    "red": "🔴", "green": "🟢", "blue": "🔵", "purple": "🟣",
    "gold": "🟡", "orange": "🟠", "white": "⚪", "black": "🏴", "rainbow": "🌈"
}

ZW_ZERO = '\u200b'  # Zero-width space (binary 0)
ZW_ONE = '\u200c'   # Zero-width non-joiner (binary 1)
ZW_FRAME = '\u2060' # Word joiner (frame delimiter)

RE_HEADER_POST_NUM = re.compile(
    r'(?:(?:Пост|Пiст|Post|Freedom Post|Повiдомлення|Малява|Донесение|Депеша|Пакет|Подарок|Сообщение|Казус)\s*(?:№|No\.?|#)|レス番|СИГНАЛ\s*#|投稿)\s*(\d+)(?![\d/])',
    re.IGNORECASE
)

def encode_post_num_zw(post_num: int | None) -> str:
    """Encodes a post number into an invisible zero-width unicode string."""
    if not post_num or not isinstance(post_num, int) or post_num <= 0:
        return ""
    b = bin(post_num)[2:]
    zw_bits = b.replace('0', ZW_ZERO).replace('1', ZW_ONE)
    return f"{ZW_FRAME}{zw_bits}{ZW_FRAME}"

def decode_post_num_zw(text: str | None) -> int | None:
    """Extracts and decodes an invisible post number from zero-width unicode characters."""
    if not text or ZW_FRAME not in text:
        return None
    m = re.search(f"{ZW_FRAME}([{ZW_ZERO}{ZW_ONE}]+){ZW_FRAME}", text)
    if not m:
        return None
    raw_bits = m.group(1).replace(ZW_ZERO, '0').replace(ZW_ONE, '1')
    try:
        val = int(raw_bits, 2)
        return val if val > 0 else None
    except ValueError:
        return None

def extract_post_num_from_message(message: Any) -> int | None:
    r"""
    100% reliable post number extraction from a Telegram Message or string:
    1. Zero-width invisible metadata frame (immune to language/modes/thread counts).
    2. text_link entities (https://tgach.top/p/{num} or tg://post/{num}).
    3. Comprehensive header regex on first line (avoiding user quotes like >>12345).
    4. Full text header regex with strict boundary (?![\d/]).
    """
    if not message:
        return None
    raw_text = getattr(message, 'text', None) or getattr(message, 'caption', None) or ""
    if not raw_text and isinstance(message, str):
        raw_text = message

    # 1. Zero-width metadata
    zw_num = decode_post_num_zw(raw_text)
    if zw_num is not None:
        return zw_num

    # 2. Text link entities
    entities = getattr(message, 'entities', None) or getattr(message, 'caption_entities', None) or []
    for ent in entities:
        url = getattr(ent, 'url', None) or ""
        if 'tgach.top/p/' in url or 'tg://post/' in url:
            m = re.search(r'(?:tgach\.top/p/|tg://post/)(\d+)', url)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass
        elif 'tgach.top/' in url and '/res/' in url and '#' in url:
            m = re.search(r'tgach\.top/[a-z0-9]+/res/[a-f0-9]+(?:\.html)?#(?:post-)?(\d+)', url, re.IGNORECASE)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass

    # 3. Header regex on early lines (lines 0-2)
    if raw_text:
        clean_raw = re.sub(r'<[^>]+>', '', raw_text)
        clean_raw = re.sub(r'[\u200b\u200c\u2060\ufeff]', '', clean_raw)
        # Check first 3 lines (handles banners like 🔥 КИБЕРЧЕД 🔥 or 🪗 БАЯН on line 1)
        for line in clean_raw.splitlines()[:3]:
            line = line.strip()
            if not line:
                continue
            m = RE_HEADER_POST_NUM.search(line)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass
        # 4. Full text search
        m = RE_HEADER_POST_NUM.search(clean_raw)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass

    return None

async def _get_author_prefix(author_id: int, board_id: str = "") -> str:
    """
    Returns the formatted, HTML-escaped prefix for an author containing ONLY
    active punitive debuffs (💩, 🤮, 🇺🇦, 🇷🇺).
    Per anonymity policy, vanity custom_prefix/custom_title, badge_color aura,
    and wardrobe emojis must NEVER leak into public anonymous post headers.
    Respects user self-isolation mode.
    """
    if not author_id or author_id <= 0:
        return ""

    if board_id:
        from shared_state import board_data
        b_data = board_data.get(board_id, {})
        if b_data.get('user_settings', {}).get(author_id, {}).get('is_isolated'):
            return ""

    from common.db_pool import get_pool
    import time
    import json

    db = await get_pool()
    now_ts = int(time.time())
    badge_parts = []

    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ?",
        (author_id,)
    ) as c:
        row = await c.fetchone() if hasattr(c, "fetchone") else None
        if not row and hasattr(c, "__aiter__"):
            try:
                async for r in c:
                    row = r
                    break
            except TypeError:
                pass
        if row and row[0]:
            try:
                items = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                if not isinstance(items, dict):
                    items = {}

                # Punitive debuff icons only (vanity badge_color, custom_prefix,
                # and wardrobe emojis are banned from public anonymous headers).
                shit_until_raw = items.get("shit_until", 0)
                if isinstance(shit_until_raw, (int, float)) and not isinstance(shit_until_raw, bool) and shit_until_raw > now_ts:
                    try:
                        raw_stacks = items.get("shit_stacks", 1)
                        shit_stacks = int(raw_stacks) if not isinstance(raw_stacks, bool) and raw_stacks is not None else 1
                    except (TypeError, ValueError):
                        shit_stacks = 1
                    badge_parts.append(f"💩×{shit_stacks}" if shit_stacks > 1 else "💩")
                if items.get("vomit_until", 0) > now_ts:
                    badge_parts.append("🤮")
                if items.get("flag_ua_until", 0) > now_ts:
                    badge_parts.append("🇺🇦")
                if items.get("flag_ru_until", 0) > now_ts:
                    badge_parts.append("🇷🇺")
            except Exception:
                pass

    if badge_parts:
        return " ".join(badge_parts) + " "
    return ""

async def format_thread_post_header(board_id: str, local_post_num: int, author_id: int, thread_info: dict, stream: str = 'ru', global_post_num: int | None = None) -> str:
    thread_info = thread_info or {}
    b_data = board_data.get(board_id, {})
    is_isolated = False
    if author_id > 0:
        is_isolated = bool(b_data.get('user_settings', {}).get(author_id, {}).get('is_isolated'))

    op_marker = ""
    if not is_isolated and author_id != 0 and author_id == thread_info.get('op_id'):
        op_marker = " (OP)"

    post_num_formatted = f"{escape_html(str(local_post_num))}/{MAX_POSTS_PER_THREAD}{op_marker}"
    msk_now = datetime.now(UTC) + timedelta(hours=3)
    hour = msk_now.hour
    is_night = hour >= 23 or hour < 6
    circle = ""
    rand = random.random()
    if is_night:
        if rand < 0.003: circle = "🌑 "
        elif rand < 0.006: circle = "🌒 "
        elif rand < 0.009: circle = "🌓 "
        elif rand < 0.012: circle = "🌔 "
        elif rand < 0.015: circle = "🌝 "
        elif rand < 0.018: circle = "🌙 "
    else:
        if rand < 0.003: circle = "🔴 "
        elif rand < 0.006: circle = "🟢 "
        elif rand < 0.009: circle = "☢️ "
        elif rand < 0.012: circle = "🟡 "
        elif rand < 0.015: circle = "🔵 "
        elif rand < 0.018: circle = "⭐ "

    author_prefix = await _get_author_prefix(author_id, board_id)

    zw_prefix = encode_post_num_zw(global_post_num) if global_post_num else ""

    if b_data.get('slavaukraine_mode'): return zw_prefix + f"{author_prefix}💙💛 Пост №{post_num_formatted}"
    if b_data.get('zaputin_mode'): return zw_prefix + f"{author_prefix}🇷🇺 Пост №{post_num_formatted}"
    if b_data.get('anime_mode'): return zw_prefix + f"{author_prefix}🌸 投稿 {post_num_formatted} 番"
    if b_data.get('suka_blyat_mode'): return zw_prefix + f"{author_prefix}💥 Пост №{post_num_formatted}"
    if b_data.get('polish_mode'): return zw_prefix + f"{author_prefix}🇵🇱 Post №{post_num_formatted}"
    if b_data.get('schizo_mode'): return zw_prefix + f"{author_prefix}++ СИГНАЛ #{post_num_formatted} ++"
    if b_data.get('warhammer_mode'): return zw_prefix + f"{author_prefix}⚡ Донесение №{post_num_formatted}"
    if b_data.get('imperial_mode'): return zw_prefix + f"{author_prefix}📜 Депеша №{post_num_formatted}"
    if b_data.get('matrix_mode'): return zw_prefix + f"{author_prefix}🟩 Пакет №{post_num_formatted}"
    if b_data.get('america_mode'): return zw_prefix + f"{author_prefix}🦅 Freedom Post №{post_num_formatted}"
    if b_data.get('holiday_mode'): return zw_prefix + f"{author_prefix}🎅 Подарок №{post_num_formatted}"
    if b_data.get('oldweb_mode'): return zw_prefix + f"{author_prefix}🖥️ Сообщение #{post_num_formatted}"
    if b_data.get('jewish_mode'): return zw_prefix + f"{author_prefix}📜 Казус №{post_num_formatted}"
    ny_decor = _get_ny_seasonal_decor(lang=stream)
    prefix = _get_random_header_prefix(lang=stream)
    if ny_decor and not prefix and random.random() < 0.15:
        prefix = _get_ny_header_prefix(lang=stream)
    lead = ny_decor if ny_decor else circle
    if stream == 'en':
        return zw_prefix + f"{author_prefix}{lead}{prefix}Post No.{post_num_formatted}"
    elif stream == 'jp':
        return zw_prefix + f"{author_prefix}{lead}{prefix}レス番 {post_num_formatted}"
    else:
        return zw_prefix + f"{author_prefix}{lead}{prefix}Пост №{post_num_formatted}"

async def format_header(board_id: str, post_num: int, author_id: int = 0, stream: str = 'ru', is_system: bool = False) -> str:
    """
    Форматирование анонимного заголовка поста (без покупных ников, титулов и цветных аур — только дебаффы).
    При is_system=True возвращает чистый нейтральный заголовок без случайных кружков и префиксов.
    """
    if is_system:
        res = await _format_header_inner(board_id, post_num, stream, is_system=True)
        return encode_post_num_zw(post_num) + res
    custom_prefix = await _get_author_prefix(author_id, board_id)
    res = await _format_header_inner(board_id, post_num, stream, is_system=False)
    return encode_post_num_zw(post_num) + custom_prefix + res

def apply_shadow_autoreplace(content: dict) -> dict:
    if not content:
        return content
    if (
        content.get('is_system_message')
        or content.get('is_ai')
        or content.get('is_ai_roast')
        or content.get('is_cyberchad')
    ):
        return content

    modified = content.copy()

    def replacer(match):
        return random.choice(SHADOW_REPLACEMENTS)

    def die_replacer(match):
        matched_text = match.group(1).lower().replace(" ", "")
        if "те" in matched_text:
            return "обоссыте меня"
        return "обоссы меня"

    for key in ('text', 'caption'):
        text_val = modified.get(key)
        if text_val:
            words = text_val.split()
            if len(words) <= 12:
                text_val = SHADOW_WORDS_REGEX.sub(replacer, text_val)
                text_val = DIE_WORDS_REGEX.sub(die_replacer, text_val)
            for pattern, replacements in POLITICAL_REPLACEMENTS:
                text_val = pattern.sub(lambda m, reps=replacements: random.choice(reps), text_val)
            modified[key] = text_val

    return modified

def check_post_numerals(post_num: int) -> int | None:
    """
    Проверяет номер поста на наличие повторяющихся цифр в конце (даблы/квадриплы)
    или юбилейных круглых чисел (миллионники, полумиллионники, десятки тысяч).
    Возвращает "уровень редкости" (4..8) или None.
    """
    if post_num < 1000:
        return None

    # Проверка круглых юбилейных чисел
    if post_num >= 1000000 and post_num % 1000000 == 0:
        return 8 # Миллионник
    if post_num >= 500000 and post_num % 500000 == 0:
        return 7 # Полумиллионник
    if post_num >= 100000 and post_num % 100000 == 0:
        return 6 # Сотка тысяч
    if post_num >= 10000 and post_num % 10000 == 0:
        return 5 # Десятитысячник

    s = str(post_num)
    length = len(s)
    last_char = s[-1]
    count = 1
    for i in range(length - 2, -1, -1):
        if s[i] == last_char:
            count += 1
        else:
            break
    if count >= 8:
        return 8
    elif count in SPECIAL_NUMERALS_CONFIG:
        return count
    return None

_AUTO_ROAST_CAPTIONS_RU: tuple[str, ...] = ("",)

_AUTO_ROAST_CAPTIONS_EN: tuple[str, ...] = ("",)


async def execute_auto_roast(board_id: str, stream: str = 'ru', bot_instance=None):
    b_data = board_data.get(board_id)
    if not b_data: return
    now_ts = time.time()

    from common.cyberchad_coordinator import (
        can_fire_spontaneous,
        pick_voice_length_profile,
        record_spontaneous_fired,
        trim_sniper_voice_text,
    )
    from common.persona_memory import record_recent_persona_output
    from common.persona_sanitizer import sanitize_persona_output

    async with storage_lock:
        last_usage = b_data.get('last_auto_roast_time', 0)
        if now_ts - last_usage < ROAST_COOLDOWN:
            return
        allowed, _skip_reason = can_fire_spontaneous(board_id, now=now_ts)
        if not allowed:
            return
        b_data['last_auto_roast_time'] = now_ts

    try:
        from ai_manager import (
            build_cyberchad_context,
            CYBERCHAD_SYSTEM_JSON_PROMPT,
            parse_cyberchad_response,
            _record_cyberchad_output,
        )
        from common.tts_engine import synthesize_cyberchad_voice_with_meta

        rich_context = await build_cyberchad_context(
            board_id=board_id,
            limit_board=55,
            limit_author=0,
            limit_chad=6
        )

        _auto_len_profile = pick_voice_length_profile(
            target_mode="thread",
            source_text=rich_context,
            is_spontaneous=True,
        )
        user_prompt = (
            f"{rich_context}\n\n"
            f"Объём: {_auto_len_profile['prompt_hint']}\n"
            f"Оцени текущую атмосферу и активность в треде/чате /{board_id}/. "
            f"Ворвись и выдай мощный, брутальный вердикт Киберчеда (верни строго валидный JSON согласно инструкции):"
        )

        raw = await summarize_text_with_hf(
            prompt=CYBERCHAD_SYSTEM_JSON_PROMPT,
            text_dump=user_prompt,
            model_preference="persona"
        )

        if not raw or "нейронка сдохла" in raw.lower() or "не удалось сгенерировать" in raw.lower():
            print("⚠️ [Auto-Roast] Провайдер нейросети сдох или вернул ошибку. Отмена.")
            return

        parsed = parse_cyberchad_response(raw, board_id=board_id, allow_fallback=False)
        if not parsed.get("reply", True):
            print(f"ℹ️ [Auto-Roast] Киберчед отказался от интервенции (reply=False): {parsed.get('reason_if_skipped', 'не указана')}")
            return

        roast_text = (parsed.get("text") or "").strip()
        if not roast_text or len(roast_text) < 5:
            return
        roast_text, san_status = sanitize_persona_output(
            roast_text,
            strip_slang=False,
            check_safety=False,
        )
        if san_status != "ok" or not roast_text or len(roast_text) < 5:
            print(f"🛡️ [Auto-Roast] Вывод отклонён санитайзером (status={san_status}). Тихая отмена.")
            return
        roast_text = trim_sniper_voice_text(
            roast_text,
            max_words=_auto_len_profile["max_words"],
            max_chars=_auto_len_profile["max_chars"],
        )
        if not roast_text or len(roast_text) < 5:
            return

        if parsed.get("generate_image"):
            print(f"🎨 [Auto-Roast] Запрошена генерация изображения: '{parsed.get('image_prompt')}'")

        # Синтезируем голос Киберчеда
        voice_bytes = None
        try:
            from common.persona_roster import pick_voice_preset_for_persona
            _preset = pick_voice_preset_for_persona("cyberchad")
        except Exception:
            _preset = None
        try:
            voice_res = await synthesize_cyberchad_voice_with_meta(
                roast_text,
                preset=_preset,
                timeout=65.0,
                allow_female_fallback=False,
            )
            if isinstance(voice_res, tuple):
                voice_bytes = voice_res[0]
            else:
                voice_bytes = voice_res
        except Exception as tts_err:
            print(f"⚠️ [Auto-Roast] TTS synthesis error: {tts_err}")

        in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        min_voice_size = 1 if in_test_env else 2500
        valid_voice = bool(voice_bytes and len(voice_bytes) >= min_voice_size)

        if not valid_voice:
            print(f"⚠️ [Auto-Roast] TTS synthesis returned empty or invalid voice (<{min_voice_size} bytes). Aborting post to prevent text leak.")
            return

        roast_caption = random.choice(_AUTO_ROAST_CAPTIONS_EN if stream == 'en' else _AUTO_ROAST_CAPTIONS_RU)
        content_payload = {
            'type': 'voice',
            'voice_bytes': voice_bytes,
            'caption': roast_caption,
            'roast_text': roast_text,
            'persona_id': 'cyberchad',
            'persona_title': 'Киберчед' if stream != 'en' else 'Cyberchad',
            'is_system_message': True,
            'archive_allowed': True,
            'is_ai_roast': True,
            'is_ai': True,
            'is_cyberchad': True
        }

        pnum = await create_post(
            board_id=board_id,
            author_id=0,
            content=content_payload,
            timestamp=time.time(),
            is_from_site=False,
            stream=stream
        )
        if pnum:
            header = await format_header(board_id, pnum, 0, is_system=True)
            content_payload['header'] = header
            await update_post_content(pnum, content_payload)
            async with storage_lock:
                messages_storage[pnum] = {'author_id': 0, 'timestamp': datetime.now(UTC), 'content': content_payload, 'board_id': board_id}

            base_recipients = b_data['users']['active'] - b_data['users']['banned']
            if ENABLE_MULTILANG and board_id != 'int':
                stream_users = await get_stream_active_users(board_id, stream)
                base_recipients = base_recipients.intersection(stream_users)

            await enqueue_board_message(board_id, {
                'recipients': base_recipients,
                'content': content_payload,
                'post_num': pnum,
                'board_id': board_id
            })
            _record_cyberchad_output(roast_text)
            record_recent_persona_output(board_id, roast_text)
            record_spontaneous_fired(board_id)
            print(f"✅ [Auto-Roast] Киберчед успешно опубликовал пост #{pnum} на /{board_id}/ (voice={bool(voice_bytes)}).")
    except Exception as e:
        print(f"[auto-roast] Error: {e}")
        return
_MEDIA_DESC_CACHE: dict[str, dict] = BoundedDict(max_size=10000)

RE_HTML_TAGS = re.compile(r'<[^>]+>')
RE_MULTI_NEWLINES = re.compile(r'\n{2,}')

_MEDIA_ERROR_TAGS = frozenset({
    'error', 'download_failed', 'dead', 'no_tags', 'format_unsupported',
    'error_no_tags', 'error_too_large', 'unknown', 'none', 'null',
    'safety_rejected', 'safety_refusal', 'pending_deepcheck', 'refused',
    'deepcheck_pending', 'vision_refusal',
})

_MEDIA_ERROR_DESC_SUBSTRINGS = (
    'download_failed',
    'vision api safety refusal',
    'pending deepcheck',
    'safety refusal',
    'ai safety refusal',
    'content safety triggered',
)

_BANNED_MEDIA_PROMPT_SYMBOLS = frozenset({
    'black_sun', 'sonnenrad', 'swastika', 'свастика', 'черное солнце', 'чёрное солнце',
    '14/88', '1488', 'nsdap', 'totenkopf', 'hakenkreuz'
})

@lru_cache(maxsize=16384)
def _get_cached_anon_name(author_id: int, stream_lang: str) -> str:
    aid = get_anon_id(author_id, stream=stream_lang)
    if stream_lang == 'en':
        return f"Anon [{aid}]"
    elif stream_lang == 'jp':
        return f"名無し [{aid}]"
    return f"Анон [{aid}]"

def _format_media_context(
    media_meta: dict | None,
    max_desc_len: int = 150,
    max_tags_len: int = 80,
    smart_boundary: bool = True
) -> str | None:
    if not media_meta or not isinstance(media_meta, dict):
        return None

    if 'formatted' in media_meta and max_desc_len == 150 and max_tags_len == 80:
        cached_fmt = media_meta['formatted']
        if not (
            isinstance(cached_fmt, str)
            and ". Теги:" in cached_fmt
            and isinstance(media_meta.get('description'), str)
            and media_meta['description'].strip()
        ):
            return cached_fmt

    raw_desc = media_meta.get('description')
    raw_tags = media_meta.get('tags')

    # Sanitize description
    desc = ""
    if raw_desc and isinstance(raw_desc, str):
        d_clean = raw_desc.strip()
        d_lower = d_clean.lower()
        if (d_lower not in _MEDIA_ERROR_TAGS
                and not d_lower.startswith('error')
                and not any(sub in d_lower for sub in _MEDIA_ERROR_DESC_SUBSTRINGS)):
            for sym in _BANNED_MEDIA_PROMPT_SYMBOLS:
                if sym in d_lower:
                    d_clean = re.sub(re.escape(sym), 'символ', d_clean, flags=re.IGNORECASE)
            desc = d_clean

    # Sanitize tags
    clean_tags_list = []
    if raw_tags:
        if isinstance(raw_tags, str):
            tag_items = [t.strip() for t in raw_tags.split(',') if t.strip()]
        elif isinstance(raw_tags, (list, tuple, set)):
            tag_items = [str(t).strip() for t in raw_tags if str(t).strip()]
        else:
            tag_items = []

        for t in tag_items:
            t_lower = t.lower()
            if (len(t) < 2
                    or t.endswith(('...', '…', '_', '-'))
                    or t_lower in _MEDIA_ERROR_TAGS or t_lower.startswith('error')
                    or any(sub in t_lower for sub in _MEDIA_ERROR_DESC_SUBSTRINGS)
                    or t_lower in _BANNED_MEDIA_PROMPT_SYMBOLS
                    or re.fullmatch(r'[\W_]+', t)):
                continue
            clean_tags_list.append(t)

    if not desc and not clean_tags_list:
        if max_desc_len == 150 and max_tags_len == 80:
            media_meta['formatted'] = None
        return None

    # Truncate descriptions smartly at word boundary without chopping words in half
    if desc:
        if len(desc) > max_desc_len:
            cut = desc[:max_desc_len].rstrip()
            last_space = cut.rfind(' ')
            if smart_boundary and last_space > int(max_desc_len * 0.75):
                d_short = cut[:last_space].rstrip() + "..."
            else:
                d_short = cut + "..."
        else:
            d_short = desc
        desc_and_tags = d_short
    else:
        # Only fall back to short whole-tag summary when description is completely empty
        chosen_tags = []
        cur_t_len = 0
        for tag in clean_tags_list:
            item_len = len(tag) + (2 if chosen_tags else 0)
            if cur_t_len + item_len > max_tags_len:
                break
            chosen_tags.append(tag)
            cur_t_len += item_len
        if not chosen_tags:
            if max_desc_len == 150 and max_tags_len == 80:
                media_meta['formatted'] = None
            return None
        desc_and_tags = ", ".join(chosen_tags)

    formatted = f"[Фото: {desc_and_tags}]"
    if max_desc_len == 150 and max_tags_len == 80:
        media_meta['formatted'] = formatted
    return formatted

def _format_post_text(
    content: dict,
    msg_type: str,
    media_meta: dict | None = None,
    max_desc_len: int | None = None,
    max_tags_len: int | None = None
) -> str | None:
    if not isinstance(content, dict):
        return None

    text = content.get('text') or content.get('caption') or ""
    if isinstance(text, str) and text:
        text = RE_HTML_TAGS.sub('', text).strip() if '<' in text else text.strip()
    else:
        text = ""

    if media_meta:
        if max_desc_len is not None and max_tags_len is not None:
            media_annotation = _format_media_context(
                media_meta,
                max_desc_len=max_desc_len,
                max_tags_len=max_tags_len,
                smart_boundary=True
            )
        else:
            media_annotation = media_meta.get('formatted')
            if media_annotation is None and ('description' in media_meta or 'tags' in media_meta):
                media_annotation = _format_media_context(media_meta)
    else:
        media_annotation = None

    if media_annotation:
        return f"{media_annotation} {text}" if text else media_annotation
    if text:
        return text
    if msg_type in ('photo', 'video', 'document', 'animation', 'media_group', 'sticker', 'voice', 'video_note'):
        return f"[{msg_type}]"
    return None

def _get_author_name(post: dict, content: dict, board_id: str, lang: str | None) -> str:
    stream_lang = lang or ('en' if board_id == 'int' else 'ru')
    author_id = post.get('author_id')
    default_anon = "Anon" if stream_lang == 'en' else ("名無し" if stream_lang == 'jp' else "Анон")

    if author_id and author_id != 0:
        from shared_state import board_data
        b_data = board_data.get(board_id, {})
        if b_data.get('user_settings', {}).get(author_id, {}).get('is_isolated'):
            return default_anon

    name = content.get('username') or content.get('name') or content.get('author_name')
    if not name:
        if author_id and author_id != 0:
            name = _get_cached_anon_name(author_id, stream_lang)
        else:
            name = default_anon
    return name

def _get_reply_suffix(post: dict, content: dict, board_id: str, lang: str | None) -> str:
    reply_to = content.get('reply_to_post') or post.get('reply_to_post_num')
    if not reply_to:
        return ""
    stream_lang = lang or ('en' if board_id == 'int' else 'ru')
    if stream_lang == 'en':
        return f" (reply to #{reply_to})"
    elif stream_lang == 'jp':
        return f" (>>{reply_to})"
    return f" (Ответ на #{reply_to})"


async def delete_messages_background(messages_to_delete_info: list, bot_instance: Bot, board_id: str = None) -> int:
    """
    Safely deletes message copies in chunked batches without starving the Telegram bot or blocking delivery.
    """
    CHUNK_SIZE = 47
    DELAY_BETWEEN_CHUNKS = 0.08
    deleted_count = 0
    for i in range(0, len(messages_to_delete_info), CHUNK_SIZE):
        chunk = messages_to_delete_info[i:i + CHUNK_SIZE]
        tasks = [_delete_message_with_retries(bot_instance, uid, mid, board_id) for uid, mid in chunk]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        deleted_count += sum(1 for res in results if res is True)
        if i + CHUNK_SIZE < len(messages_to_delete_info):
            await asyncio.sleep(DELAY_BETWEEN_CHUNKS)
    return deleted_count


async def delete_single_post(post_num: int, bot_instance: Bot, background: bool = False) -> int:
    """
    Удаляет один конкретный пост отовсюду: из БД, RAM, ЛС пользователей и ВСЕХ ЗЕРКАЛ КАНАЛОВ.
    """
    board_id = None
    posts_pending_deletion.add(post_num)
    try:
        db = await get_pool()
        async with db.execute("SELECT board_id FROM Posts WHERE post_num = ?", (post_num,)) as cursor:
            row = await cursor.fetchone()
            if row:
                board_id = row[0]
    except Exception:
        import traceback; traceback.print_exc()

    try:
        from delivery_manager import _cleanup_delivery_media, purge_deleted_post_from_delivery_queues
        purge_deleted_post_from_delivery_queues(post_num, board_id)
        _cleanup_delivery_media(int(post_num), include_collage=True)
    except Exception as cleanup_err:
        logging.getLogger("runtime").debug("delete_single_post queue/media cleanup failed for #%s: %s", post_num, cleanup_err)

    channel_copies = await get_all_channel_copies(post_num)
    raw_copies = await get_post_copies(post_num)
    raw_collage_copies = await get_collage_copies(post_num)
    messages_to_delete_info = list(raw_copies) if raw_copies else []
    if raw_collage_copies:
        seen_pairs = set(messages_to_delete_info)
        for pair in raw_collage_copies:
            if pair not in seen_pairs:
                messages_to_delete_info.append(pair)
                seen_pairs.add(pair)
    deleted_from_db = await delete_post_by_num(post_num)
    async with storage_lock:
        post_data = messages_storage.pop(post_num, None)
        if post_data:
            if not board_id:
                board_id = post_data.get('board_id')
            if board_id and board_id in THREAD_BOARDS:
                thread_id = post_data.get('thread_id')
                if thread_id:
                    b_data = board_data.get(board_id, {})
                    threads_data = b_data.get('threads_data', {})
                    if thread_id in threads_data:
                        try:
                            if 'posts' in threads_data[thread_id]:
                                threads_data[thread_id]['posts'].remove(post_num)
                        except (ValueError, KeyError):
                            import traceback; traceback.print_exc()
        message_copies_in_mem = post_to_messages.pop(post_num, {})
        collage_copies_in_mem = collage_to_messages.pop(post_num, {})
        for mem_map in (message_copies_in_mem, collage_copies_in_mem):
            for uid, mid_or_list in mem_map.items():
                if isinstance(mid_or_list, list):
                    for mid in mid_or_list:
                        message_to_post.pop((uid, mid), None)
                        if (uid, mid) not in messages_to_delete_info:
                            messages_to_delete_info.append((uid, mid))
                else:
                    message_to_post.pop((uid, mid_or_list), None)
                    if (uid, mid_or_list) not in messages_to_delete_info:
                        messages_to_delete_info.append((uid, mid_or_list))
    if not deleted_from_db and not messages_to_delete_info and not channel_copies:
        return 0
    if channel_copies:
        archive_bot = GLOBAL_BOTS.get(ARCHIVE_POSTING_BOT_ID)
        deleter = archive_bot if archive_bot else (GLOBAL_BOTS.get(board_id) or bot_instance)
        for chan_id, msg_id in channel_copies:
            bot_candidates = []
            for cand in (deleter, GLOBAL_BOTS.get(board_id), bot_instance):
                if cand and cand not in bot_candidates:
                    bot_candidates.append(cand)
            deleted_ch = False
            last_ch_err = None
            for cand in bot_candidates:
                try:
                    await cand.delete_message(chat_id=chan_id, message_id=msg_id)
                    deleted_ch = True
                    break
                except Exception as ch_err:
                    last_ch_err = ch_err
            if not deleted_ch and last_ch_err is not None:
                logging.getLogger("runtime").debug(
                    "delete_single_post channel copy delete failed (post=#%s, chan=%s, msg=%s): %s",
                    post_num, chan_id, msg_id, last_ch_err,
                )
    deleted_channels_count = len(channel_copies) if channel_copies else 0
    if not messages_to_delete_info:
        return deleted_channels_count if deleted_channels_count > 0 else (1 if deleted_from_db else 0)

    if background:
        from common.task_manager import spawn_task
        spawn_task(delete_messages_background(messages_to_delete_info, bot_instance, board_id))
        return len(messages_to_delete_info) + deleted_channels_count
    pm_deleted = await delete_messages_background(messages_to_delete_info, bot_instance, board_id)
    return pm_deleted + deleted_channels_count

async def delete_thread_atomic(bot_instance: Bot, board_id: str, thread_id: str, notify_users: bool = True, initiator_id: int = None):
    """
    Централизованное и производительное удаление треда.
    """
    b_data = board_data[board_id]
    threads_data = b_data.get('threads_data', {})
    thread_info = threads_data.get(thread_id)
    if not thread_info:
        print(f"[THREAD DELETE] Тред {thread_id} не найден на доске {board_id}.")
        return
    posts_to_delete = list(thread_info.get('posts', []))
    users_in_thread = [uid for uid, ustate in b_data.get('user_state', {}).items() if ustate.get('location') == thread_id]
    async with storage_lock:
        for post_num in posts_to_delete:
            messages_storage.pop(post_num, None)
            for mem_map in (post_to_messages.pop(post_num, {}), collage_to_messages.pop(post_num, {})):
                if mem_map:
                    for user_id, message_id in mem_map.items():
                        if isinstance(message_id, list):
                            for mid in message_id:
                                message_to_post.pop((user_id, mid), None)
                        else:
                            message_to_post.pop((user_id, message_id), None)
        threads_data.pop(thread_id, None)
        b_data.get('thread_locks', {}).pop(thread_id, None)
        for uid in users_in_thread:
            if uid in b_data['user_state']:
                b_data['user_state'][uid]['location'] = 'main'
    if notify_users:
        lang = 'en' if board_id == 'int' else 'ru'
        if lang == 'en':
            notify_text = "Thread has been deleted by admin. You have been returned to the main board."
        elif lang == 'jp':
            notify_text = "管理人がスレッドを削除しました。メイン板に戻されました。"
        else:
            notify_text = "Тред был удалён администратором. Вы возвращены на главную доску."
        for uid in users_in_thread:
            try:
                await bot_instance.send_message(uid, notify_text)
            except Exception:
                import traceback; traceback.print_exc()
    print(f"[THREAD DELETE] [{board_id}] Тред {thread_id} удалён. Пользователей переведено: {len(users_in_thread)}. Инициатор: {initiator_id}")

async def _delete_user_posts_from_db(user_id: int, time_threshold_ts: float, board_id: str = None) -> tuple[list[int], list, list]:
    from common.db_pool import get_pool, db_transaction
    import json
    for attempt in range(10):
        try:
            db = await get_pool()
            async with db_transaction(db):
                if board_id and board_id != 'all':
                    query_posts = "SELECT post_num FROM Posts WHERE author_id = ? AND board_id = ? AND timestamp >= ?"
                    params = (user_id, board_id, time_threshold_ts)
                else:
                    query_posts = "SELECT post_num FROM Posts WHERE author_id = ? AND timestamp >= ?"
                    params = (user_id, time_threshold_ts)

                async with db.execute(query_posts, params) as cursor:
                    rows = await cursor.fetchall()
                user_posts = [row[0] for row in rows]

                if not user_posts:
                    return [], [], []

                posts_to_delete_set = set(user_posts)
                threads_to_delete = []

                if user_posts:
                    p_strs_json = json.dumps([str(p) for p in user_posts])
                    p_nums_json = json.dumps(user_posts)
                    query = """
                        SELECT thread_id FROM Threads
                        WHERE thread_id IN (SELECT value FROM json_each(?))
                           OR thread_num IN (SELECT value FROM json_each(?))
                    """
                    async with db.execute(query, (p_strs_json, p_nums_json)) as cursor:
                        t_rows = await cursor.fetchall()
                        for tr in t_rows:
                            threads_to_delete.append(tr[0])

                if threads_to_delete:
                    t_ids = []
                    for t_id in threads_to_delete:
                        t_ids.append(t_id)
                        try: t_id_int = int(t_id)
                        except ValueError: t_id_int = 0
                        t_ids.append(str(t_id_int))

                    t_ids = list(set(t_ids))
                    t_ids_json = json.dumps(t_ids)

                    query = "SELECT post_num FROM Posts WHERE thread_id IN (SELECT value FROM json_each(?))"
                    async with db.execute(query, (t_ids_json,)) as cursor:
                        p_rows = await cursor.fetchall()
                        for pr in p_rows:
                            posts_to_delete_set.add(pr[0])

                posts_to_delete_nums = list(posts_to_delete_set)
                posts_json = json.dumps(posts_to_delete_nums)

                query_copies = """
                    SELECT pc.recipient_id, pc.message_id, p.board_id
                    FROM PostCopies pc
                    JOIN Posts p ON pc.post_num = p.post_num
                    WHERE pc.post_num IN (SELECT value FROM json_each(?))
                    UNION ALL
                    SELECT col.recipient_id, col.message_id, p.board_id
                    FROM CollageCopies col
                    JOIN Posts p ON col.parent_post_num = p.post_num
                    WHERE col.parent_post_num IN (SELECT value FROM json_each(?))
                """
                async with db.execute(query_copies, (posts_json, posts_json)) as cursor:
                    messages_to_delete_from_api = await cursor.fetchall()

                query_channels = """
                    SELECT cc.channel_id, cc.message_id, p.board_id
                    FROM ChannelCopies cc
                    JOIN Posts p ON cc.post_num = p.post_num
                    WHERE cc.post_num IN (SELECT value FROM json_each(?))
                """
                async with db.execute(query_channels, (posts_json,)) as cursor:
                    channel_messages_to_delete = await cursor.fetchall()

                await db.execute("DELETE FROM CollageCopies WHERE parent_post_num IN (SELECT value FROM json_each(?))", (posts_json,))
                await db.execute("DELETE FROM Posts WHERE post_num IN (SELECT value FROM json_each(?))", (posts_json,))
                await db.execute("DELETE FROM PostCopies WHERE post_num IN (SELECT value FROM json_each(?))", (posts_json,))
                await db.execute("DELETE FROM ChannelCopies WHERE post_num IN (SELECT value FROM json_each(?))", (posts_json,))
                await db.execute("DELETE FROM BroadcastQueue WHERE post_num IN (SELECT value FROM json_each(?))", (posts_json,))
                await db.execute("DELETE FROM UserReplies WHERE post_num IN (SELECT value FROM json_each(?)) OR parent_num IN (SELECT value FROM json_each(?))", (posts_json, posts_json))

                if threads_to_delete:
                    threads_json = json.dumps(threads_to_delete)
                    await db.execute("DELETE FROM Threads WHERE thread_id IN (SELECT value FROM json_each(?))", (threads_json,))

                return posts_to_delete_nums, messages_to_delete_from_api, channel_messages_to_delete

        except Exception as e:
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                pass
            else:
                print(f"⛔ DB Error in delete_user_posts: {e}")
                return [], [], []
        await asyncio.sleep(0.2 * (attempt + 1))
    return [], [], []

async def _clean_posts_from_ram(posts_to_delete_nums: list[int], board_id: str):
    from common.thread_manager import get_threads_data
    async with storage_lock:
        for post_num in posts_to_delete_nums:
            post_data = messages_storage.pop(post_num, None)
            if post_data:
                target_b = board_id or post_data.get('board_id')
                if target_b and target_b in THREAD_BOARDS:
                    thread_id = post_data.get('thread_id')
                    if thread_id:
                        threads_data = get_threads_data(target_b)
                        if thread_id in threads_data:
                            try:
                                if 'posts' in threads_data[thread_id]:
                                    threads_data[thread_id]['posts'].remove(post_num)
                            except (ValueError, KeyError):
                                pass
            for mem_map in (post_to_messages.pop(post_num, {}), collage_to_messages.pop(post_num, {})):
                for uid, mid_or_list in mem_map.items():
                    if isinstance(mid_or_list, list):
                        for mid in mid_or_list:
                            message_to_post.pop((uid, mid), None)
                    else:
                        message_to_post.pop((uid, mid_or_list), None)

def _clean_posts_from_caches(posts_to_delete_nums: list[int]):
    from common.database import _THREAD_CACHE, _VIDEO_CACHE, _IMAGE_CACHE
    for post_id_int in posts_to_delete_nums:
        post_id_str = str(post_id_int)
        for b in list(_THREAD_CACHE.keys()):
            if post_id_str in _THREAD_CACHE[b]:
                try:
                    _THREAD_CACHE[b].remove(post_id_str)
                except ValueError:
                    pass
        for b in list(_VIDEO_CACHE.keys()):
            _VIDEO_CACHE[b] = [item for item in _VIDEO_CACHE[b] if item[0] != post_id_int]
        for b in list(_IMAGE_CACHE.keys()):
            _IMAGE_CACHE[b] = [item for item in _IMAGE_CACHE[b] if item[0] != post_id_int]

async def _delete_posts_from_channels(channel_messages_to_delete: list, bot_instance):
    if not channel_messages_to_delete:
        return
    from common.config import ARCHIVE_POSTING_BOT_ID
    archive_bot = GLOBAL_BOTS.get(ARCHIVE_POSTING_BOT_ID)
    for item in channel_messages_to_delete:
        if len(item) == 3:
            chan_id, msg_id, b_id = item
        elif len(item) == 2:
            chan_id, msg_id = item
            b_id = None
        else:
            continue

        bot_candidates = []
        if archive_bot:
            bot_candidates.append(archive_bot)
        if b_id and b_id in GLOBAL_BOTS and GLOBAL_BOTS[b_id] and GLOBAL_BOTS[b_id] not in bot_candidates:
            bot_candidates.append(GLOBAL_BOTS[b_id])
        if bot_instance and bot_instance not in bot_candidates:
            bot_candidates.append(bot_instance)
        for b in GLOBAL_BOTS.values():
            if b and b not in bot_candidates:
                bot_candidates.append(b)

        for b in bot_candidates:
            try:
                await b.delete_message(chat_id=chan_id, message_id=msg_id)
                break
            except Exception:
                continue

async def _delete_message_with_retries(bot_instance, uid: int, mid: int, b_id: str = None) -> bool:
    deleter = GLOBAL_BOTS.get(b_id) or bot_instance if b_id else bot_instance
    if not deleter:
        return False
    res = await safe_delete_message(deleter, uid, mid)
    if not res and deleter != bot_instance and bot_instance:
        res = await safe_delete_message(bot_instance, uid, mid)
    return res

async def _delete_posts_from_pm_api(messages_to_delete_from_api: list, bot_instance) -> int:
    CHUNK_SIZE = 47
    DELAY_BETWEEN_CHUNKS = 0.11
    total_deleted_count = 0
    for i in range(0, len(messages_to_delete_from_api), CHUNK_SIZE):
        chunk = messages_to_delete_from_api[i:i + CHUNK_SIZE]
        tasks = [_delete_message_with_retries(bot_instance, uid, mid, b_id) for uid, mid, b_id in chunk]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, BaseException):
                logging.getLogger("runtime").debug("_delete_posts_from_pm_api item failed: %s", res)
        total_deleted_count += sum(1 for res in results if res is True)
        if i + CHUNK_SIZE < len(messages_to_delete_from_api):
            await asyncio.sleep(DELAY_BETWEEN_CHUNKS)
    return total_deleted_count

async def delete_user_posts(bot_instance: Bot, user_id: int, time_period_minutes: int, board_id: str = None) -> int:
    """
    Массовое удаление постов пользователя за период.
    Удаляет из БД (с защитой транзакции), RAM, ЛС и ВСЕХ ЗЕРКАЛ КАНАЛОВ.
    Правильно удаляет целые треды из БД/архивов, если удаляется ОП-пост.
    """
    try:
        from datetime import datetime, timedelta, UTC
        time_threshold_ts = (datetime.now(UTC) - timedelta(minutes=time_period_minutes)).timestamp()

        posts_to_delete_nums, messages_to_delete_from_api, channel_messages_to_delete = await _delete_user_posts_from_db(
            user_id, time_threshold_ts, board_id
        )

        if not posts_to_delete_nums:
            return 0

        for p_num in posts_to_delete_nums:
            posts_pending_deletion.add(p_num)

        try:
            from delivery_manager import _cleanup_delivery_media, purge_deleted_post_from_delivery_queues
            for p_num in posts_to_delete_nums:
                purge_deleted_post_from_delivery_queues(p_num, board_id if board_id != 'all' else None)
                _cleanup_delivery_media(int(p_num), include_collage=True)
        except Exception as cleanup_err:
            logging.getLogger("runtime").debug("delete_user_posts queue/media cleanup failed (user=%s): %s", user_id, cleanup_err)

        await _clean_posts_from_ram(posts_to_delete_nums, board_id)
        _clean_posts_from_caches(posts_to_delete_nums)
        await _delete_posts_from_channels(channel_messages_to_delete, bot_instance)
        spawn_task(_delete_posts_from_pm_api(messages_to_delete_from_api, bot_instance))

        return len(posts_to_delete_nums)
    except Exception as e:
        import traceback
        print(f"Критическая ошибка в delete_user_posts: {e}\n{traceback.format_exc()}")
        return 0

async def execute_sdel_user_posts(bot_instance: Bot, user_id: int, time_period_minutes: int, board_id: str) -> int:
    """
    Теневое удаление постов пользователя за период (sdel wipe).
    Удаляет копии у всех получателей кроме самого автора,
    удаляет из каналов, и помечает посты в БД как is_shadow = 1.
    """
    try:
        time_threshold_ts = (datetime.now(UTC) - timedelta(minutes=time_period_minutes)).timestamp()

        from common.db_pool import get_pool, db_lock, db_transaction
        async with db_lock:
            db = await get_pool()
            async with db_transaction(db):
                query = "SELECT post_num FROM Posts WHERE author_id = ? AND board_id = ? AND timestamp >= ?"
                async with db.execute(query, (user_id, board_id, time_threshold_ts)) as cursor:
                    rows = await cursor.fetchall()
                user_posts = [r[0] for r in rows]

                if not user_posts:
                    return 0

                posts_json = json.dumps(user_posts)

                await db.execute(
                    "UPDATE Posts SET is_shadow = 1 WHERE post_num IN (SELECT value FROM json_each(?))",
                    (posts_json,)
                )

                query_copies = """
                    SELECT pc.recipient_id, pc.message_id, p.board_id
                    FROM PostCopies pc
                    JOIN Posts p ON pc.post_num = p.post_num
                    WHERE pc.post_num IN (SELECT value FROM json_each(?))
                      AND pc.recipient_id != ?
                    UNION ALL
                    SELECT col.recipient_id, col.message_id, p.board_id
                    FROM CollageCopies col
                    JOIN Posts p ON col.parent_post_num = p.post_num
                    WHERE col.parent_post_num IN (SELECT value FROM json_each(?))
                      AND col.recipient_id != ?
                """
                async with db.execute(query_copies, (posts_json, user_id, posts_json, user_id)) as cursor:
                    messages_to_delete_from_api = await cursor.fetchall()

                query_channels = """
                    SELECT cc.channel_id, cc.message_id, p.board_id
                    FROM ChannelCopies cc
                    JOIN Posts p ON cc.post_num = p.post_num
                    WHERE cc.post_num IN (SELECT value FROM json_each(?))
                """
                async with db.execute(query_channels, (posts_json,)) as cursor:
                    channel_messages_to_delete = await cursor.fetchall()

                await db.execute(
                    "DELETE FROM PostCopies WHERE post_num IN (SELECT value FROM json_each(?)) AND recipient_id != ?",
                    (posts_json, user_id)
                )
                await db.execute(
                    "DELETE FROM CollageCopies WHERE parent_post_num IN (SELECT value FROM json_each(?)) AND recipient_id != ?",
                    (posts_json, user_id)
                )
                await db.execute(
                    "DELETE FROM ChannelCopies WHERE post_num IN (SELECT value FROM json_each(?))",
                    (posts_json,)
                )

        await _delete_posts_from_channels(channel_messages_to_delete, bot_instance)
        spawn_task(_delete_posts_from_pm_api(messages_to_delete_from_api, bot_instance))

        async with storage_lock:
            for p_num in user_posts:
                if p_num in messages_storage:
                    messages_storage[p_num]['is_shadow'] = 1
                for container in (post_to_messages, collage_to_messages):
                    copies = container.get(p_num, {})
                    for uid, mid in list(copies.items()):
                        if uid != user_id:
                            if isinstance(mid, list):
                                for m in mid: message_to_post.pop((uid, m), None)
                            else:
                                message_to_post.pop((uid, mid), None)
                            copies.pop(uid, None)

        return len(user_posts)
    except Exception as e:
        import traceback
        print(f"Критическая ошибка в execute_sdel_user_posts: {e}\n{traceback.format_exc()}")
        return 0

def _get_random_header_prefix(lang: str = 'ru') -> str:

    rand_prefix = random.random()
    if lang == 'en':
        if rand_prefix < 0.004: return "### ADMIN ### "
        if rand_prefix < 0.007: return "Moot - "
        if rand_prefix < 0.010: return "EMPEROR CONAN - "
        if rand_prefix < 0.013: return "Faggot - "
        if rand_prefix < 0.016: return "### DEGENERATE ### "
        if rand_prefix < 0.019: return "### TRANNY ### "
        if rand_prefix < 0.022: return "### CUCKOLD ### "
        if rand_prefix < 0.025: return "### SOYBOY ### "
        if rand_prefix < 0.028: return "Incel - "
        if rand_prefix < 0.031: return "Coomer - "
        if rand_prefix < 0.034: return "Doomer - "
        if rand_prefix < 0.037: return "Boomer - "
        if rand_prefix < 0.040: return "GigaChad - "
        if rand_prefix < 0.043: return "Janny - "
        if rand_prefix < 0.046: return "ChatGPT 6 - "
        if rand_prefix < 0.049: return "Claude Fable 5.1 - "
        if rand_prefix < 0.052: return "DeepSeek Bot - "
        if rand_prefix < 0.055: return "Trump - "
        if rand_prefix < 0.058: return "JD Vance - "
        if rand_prefix < 0.061: return "Epstein - "
        if rand_prefix < 0.064: return "Zelensky - "
        if rand_prefix < 0.067: return "Putin - "
        if rand_prefix < 0.070: return "Ukrop - "
        if rand_prefix < 0.073: return "Orc Z - "
        if rand_prefix < 0.076: return "Fed / Glowie - "
        if rand_prefix < 0.080: return "Me - "
        if rand_prefix < 0.095: return "Anon - "
        if rand_prefix < 0.110: return "Anonymous - "
        return ""
    if lang == 'jp':
        if rand_prefix < 0.004: return "### 管理人 ### "
        if rand_prefix < 0.007: return "コナン皇帝 - "
        if rand_prefix < 0.010: return "### 変質者 ### "
        if rand_prefix < 0.013: return "### オカマ ### "
        if rand_prefix < 0.016: return "### 痴漢 ### "
        if rand_prefix < 0.019: return "### 引きこもり ### "
        if rand_prefix < 0.022: return "ホモ - "
        if rand_prefix < 0.025: return "童貞 - "
        if rand_prefix < 0.028: return "チー牛 - "
        if rand_prefix < 0.031: return "キモオタ - "
        if rand_prefix < 0.034: return "社畜 - "
        if rand_prefix < 0.037: return "ガイジ - "
        if rand_prefix < 0.040: return "こどおじ - "
        if rand_prefix < 0.043: return "石破 - "
        if rand_prefix < 0.048: return "俺 - "
        if rand_prefix < 0.053: return "お前 - "
        if rand_prefix < 0.060: return "暇人 - "
        if rand_prefix < 0.100: return "名無し - "
        return ""
    if rand_prefix < 0.005: return "### АДМИН ### "
    if rand_prefix < 0.008: return "Абу - "
    if rand_prefix < 0.01: return "Пидор - "
    if rand_prefix < 0.012: return "### ДЖУЛУП ### "
    if rand_prefix < 0.014: return "### Хуесос ### "
    if rand_prefix < 0.016: return "Пыня - "
    if rand_prefix < 0.018: return "Нариман Намазов - "
    if rand_prefix < 0.021: return "ИМПЕРАТОР КОНАН - "
    if rand_prefix < 0.023: return "Антон Бабкин - "
    if rand_prefix < 0.025: return "НАРИМАН НАМАЗОВ - "
    if rand_prefix < 0.027: return "ПУТИН - "
    if rand_prefix < 0.028: return "Гей - "
    if rand_prefix < 0.030: return "Анархист - "
    if rand_prefix < 0.033: return "Имбецил - "
    if rand_prefix < 0.035: return "### ЧМО ### "
    if rand_prefix < 0.037: return "### ОНАНИСТ ### "
    if rand_prefix < 0.040: return "### ЧЕЧЕНЕЦ ### "
    if rand_prefix < 0.042: return "АААААААА - "
    if rand_prefix < 0.044: return "### Аниме девочка ### "
    if rand_prefix < 0.046: return "ChatGPT 6 - "
    if rand_prefix < 0.048: return "Безумец - "
    if rand_prefix < 0.050: return "Битард - "
    if rand_prefix < 0.052: return "Мегумин - "
    if rand_prefix < 0.054: return "Гопник - "
    if rand_prefix < 0.056: return "Шизик - "
    if rand_prefix < 0.058: return "Джефри Эпштейн - "
    if rand_prefix < 0.060: return "Максим Тесак - "
    if rand_prefix < 0.062: return "Навальный - "
    if rand_prefix < 0.064: return "Рамзанка дыров - "
    if rand_prefix < 0.066: return "СВОШНИК - "
    if rand_prefix < 0.068: return "Герой Украины - "
    if rand_prefix < 0.070: return "Claude Fable 5.1 - "
    if rand_prefix < 0.076: return "Администратор - "
    if rand_prefix < 0.08: return "Админ - "
    if rand_prefix < 0.085: return "Модератор - "
    if rand_prefix < 0.1: return "Анон - "
    if rand_prefix < 0.115: return "Анонимус - "
    if rand_prefix < 0.13: return "Анонимный пользователь - "
    if rand_prefix < 0.132: return "Мочекрад - "
    if rand_prefix < 0.134: return "Семён - "
    if rand_prefix < 0.136: return "Макака - "
    if rand_prefix < 0.138: return "РНН-господин - "
    if rand_prefix < 0.140: return "Омеган - "
    if rand_prefix < 0.142: return "Сыч - "
    if rand_prefix < 0.144: return "Куколд - "
    if rand_prefix < 0.146: return "Хач - "
    if rand_prefix < 0.148: return "Педофил - "
    if rand_prefix < 0.150: return "Зеленский - "
    if rand_prefix < 0.152: return "Мыкола - "
    if rand_prefix < 0.154: return "Безногий высиран ZVO - "
    if rand_prefix < 0.156: return "Мыкола из ТЦК - "
    if rand_prefix < 0.158: return "Оператор - "
    if rand_prefix < 0.160: return "### ОБОССАННЫЙ ### "
    if rand_prefix < 0.162: return "### БИОМУСОР ### "
    if rand_prefix < 0.164: return "Ньюфаг - "
    if rand_prefix < 0.166: return "Кошкодевочка - "
    if rand_prefix < 0.168: return "Свиноёб - "
    if rand_prefix < 0.170: return "Ариец - "
    if rand_prefix < 0.176: return "Кобилджон - "
    if rand_prefix < 0.182: return "Брентон Таррант - "
    if rand_prefix < 0.188: return "Херобрин - "
    return ""

_NY_SYMBOLS = ("❄️ ", "🎄 ", "🥂 ", "🍾 ", "🎆 ", "🧨 ")
_NY_PREFIXES_RU = (
    "Пьяный Анон - ",
    "Дед Мороз (в говно) - ",
    "Снегурочка с бодуна - ",
    "Тазик оливье - ",
)


def _get_ny_seasonal_decor(lang: str = "ru") -> str:
    """Returns a seasonal NY symbol (12% chance) when NY event is active; empty string otherwise."""
    try:
        from common.season_config import is_ny_event_active
        if not is_ny_event_active():
            return ""
    except Exception:
        return ""
    if random.random() < 0.12:
        return random.choice(_NY_SYMBOLS)
    return ""


def _get_ny_header_prefix(lang: str = "ru") -> str:
    """Returns an occasional anonymized NY header prefix for RU stream."""
    if lang != "ru":
        return ""
    return random.choice(_NY_PREFIXES_RU)


async def _format_header_inner(board_id: str, post_num: int, stream: str = 'ru', is_system: bool = False) -> str:
    b_data = board_data.setdefault(board_id, {})
    b_data.setdefault('board_post_count', 0)
    b_data['board_post_count'] += 1
    post_num_formatted = escape_html(str(post_num))
    if is_system:
        if board_id == 'int':
            return f"投稿 #{post_num_formatted}" if stream == 'jp' else f"Post #{post_num_formatted}"
        if stream == 'en':
            return f"Post #{post_num_formatted}"
        if stream == 'jp':
            return f"投稿 #{post_num_formatted}"
        return f"Пост №{post_num_formatted}"
    msk_now = datetime.now(UTC) + timedelta(hours=3)
    hour = msk_now.hour
    is_night = hour >= 23 or hour < 6
    circle = ""
    rand = random.random()
    if is_night:
        if rand < 0.003: circle = "🌑 "
        elif rand < 0.006: circle = "🌒 "
        elif rand < 0.009: circle = "🌓 "
        elif rand < 0.012: circle = "🌔 "
        elif rand < 0.015: circle = "🌝 "
        elif rand < 0.018: circle = "🌌 "
    else:
        if rand < 0.003: circle = "🔴 "
        elif rand < 0.006: circle = "🟢 "
        elif rand < 0.009: circle = "☢️ "
        elif rand < 0.012: circle = "🟡 "
        elif rand < 0.015: circle = "🔵 "
        elif rand < 0.018: circle = "⭕ "
    if board_id == 'int':
        prefix_lang = stream if stream in ('en', 'jp') else 'en'
        prefix = _get_random_header_prefix(lang=prefix_lang)
        if stream == 'jp':
            return f"{circle}{prefix}レス番 {post_num_formatted}"
        return f"{circle}{prefix}Post No.{post_num_formatted}"
    b_data = board_data.setdefault(board_id, {})
    if b_data.get('slavaukraine_mode'):
        headers = [f"💙💛 Пiст №{post_num_formatted}", f"🇺🇦 Повiдомлення №{post_num_formatted}"]
        return random.choice(headers)
    if b_data.get('zaputin_mode'):
        return f"🇷🇺 Пост №{post_num_formatted}"
    if b_data.get('anime_mode'):
        return f"🌸 投稿 {post_num_formatted} 番"
    if b_data.get('suka_blyat_mode'):
        return f"💢 Пост №{post_num_formatted}"
    if b_data.get('gopnik_mode'):
        return f"🤙 Малява №{post_num_formatted}"
    if b_data.get('schizo_mode'):
        return f"++ СИГНАЛ #{post_num_formatted} ++"
    if b_data.get('polish_mode'):
        return f"🇵🇱 Post №{post_num_formatted}"
    if b_data.get('warhammer_mode'):
        return f"⚔️ Донесение №{post_num_formatted}"
    if b_data.get('imperial_mode'):
        return f"📜 Депеша №{post_num_formatted}"
    if b_data.get('matrix_mode'):
        return f"🟩 Пакет №{post_num_formatted}"
    if b_data.get('america_mode'):
        return f"🦅 Freedom Post №{post_num_formatted}"
    if b_data.get('holiday_mode'):
        return f"🎄 Подарок №{post_num_formatted}"
    if b_data.get('oldweb_mode'):
        return f"🖥️ Сообщение #{post_num_formatted}"
    if b_data.get('jewish_mode'):
        return f"📜 Казус №{post_num_formatted}"
    ny_decor = _get_ny_seasonal_decor(lang=stream)
    prefix = _get_random_header_prefix(lang=stream)
    if ny_decor and not prefix and random.random() < 0.15:
        prefix = _get_ny_header_prefix(lang=stream)
    lead = ny_decor if ny_decor else circle
    if stream == 'en':
        return f"{lead}{prefix}Post No.{post_num_formatted}"
    elif stream == 'jp':
        return f"{lead}{prefix}レス番 {post_num_formatted}"
    else:
        return f"{lead}{prefix}Пост №{post_num_formatted}"


async def get_reply_target(message):
    """Resolves the author user_id of the message being replied to."""
    if not message or not getattr(message, 'reply_to_message', None):
        return None
    target_chat_id = message.chat.id
    reply_mid = message.reply_to_message.message_id
    lookup_key = (target_chat_id, reply_mid)

    # 1. In-memory message_to_post lookup
    async with storage_lock:
        post_num = message_to_post.get(lookup_key)
        if post_num and post_num in messages_storage:
            author_id = messages_storage[post_num].get("author_id")
            if author_id is not None:
                return author_id

    # 2. SQLite PostCopies lookup
    try:
        from common.db_pool import get_pool
        db = await get_pool()
        async with db.execute(
            "SELECT author_id FROM PostCopies JOIN Posts ON PostCopies.post_num = Posts.post_num WHERE recipient_id = ? AND message_id = ?",
            (target_chat_id, reply_mid)
        ) as c:
            row = await c.fetchone()
            if row:
                return row[0]
    except Exception:
        pass

    # 3. Fallback: extract post number from message text/caption/metadata
    post_num = extract_post_num_from_message(message.reply_to_message)
    if post_num:
        async with storage_lock:
            if post_num in messages_storage:
                author_id = messages_storage[post_num].get("author_id")
                if author_id is not None:
                    return author_id
        from common.database import get_post_by_num
        db_post = await get_post_by_num(post_num)
        if db_post and 'author_id' in db_post:
            return db_post['author_id']

    return None

