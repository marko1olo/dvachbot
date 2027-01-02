# -*- coding: utf-8 -*-
"""
Централизованный модуль публикации событий в новостной канал «Тгач Новости» и канал «Лучшее».
Поддерживает:
- «Лучшее» (4+ на /b/, 3+ на малых бордах): богатый постинг с сохранением медиа (фото/видео/гиф/альбомы) и ссылок (без тега автора).
- «Тгач Новости»:
    1. Юбилеи и красивые гето-номера постов (квадриплы, квинты, миллионники).
    2. Мега-заносы в казино (выигрыши от 300,000 ₪).
    3. Апгрейды тира яхты Абу при сборе средств в Фонд Казны.
    4. Крупные рейды ОБЭП и раскулачивания олигархов.
"""

import os
import html
import random
import logging
import asyncio
from typing import Optional

from aiogram import Bot
from aiogram.utils.media_group import MediaGroupBuilder
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
)

from common.config import *
from common.board_config import BOARD_CONFIG
from common.html_utils import balance_html_tags
from common.text_utils import clean_html_tags, sanitize_html
from common.database import (
    update_post_content, add_channel_copy
)
from common.anon_identity import get_anon_id
import shared_state

logger = logging.getLogger("news_publisher")

_IN_FLIGHT_BEST_POSTS: set[int] = set()

_CASINO_QUOTES: tuple[str, ...] = (
    "ОБЭП и налоговая Абу уже взяли счастливчика на карандаш.",
    "Касса трещит, а отдел взысканий уже прогревает паяльник.",
    "Не забудь занести десятину в фонд яхты, пока не пришли приставы.",
    "Такой занос на /b/ видят реже, чем трезвого модератора в субботу.",
)
_RAID_QUOTES: tuple[str, ...] = (
    "Средства направлены на полировку вертолётной площадки на яхте Падишаха.",
    "Изъятое ушло в офшорный фонд — оффлайн-апелляция не предусмотрена.",
    "Налог удержан без сантиментов: копить под матрасом на Тгаче опасно.",
    "Падишах лично подписал ордер и передал привет любителям чахнуть над шекелями.",
)
_WHALE_QUOTES: tuple[str, ...] = (
    "Падишах благодарит за щедрый взнос в корму офшорного флота.",
    "Семьдесят процентов сгорело красиво — ровно по курсу яхтенного фонда.",
    "Трофей ушёл в коллекцию, а дым от шекелей виден аж с /b/.",
)


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _truncate_html_to_utf16(text: str, max_units: int) -> str:
    if max_units <= 0:
        return ""
    if _utf16_len(text) <= max_units:
        return text
    target = max(0, max_units - 3)
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _utf16_len(text[:mid]) <= target:
            lo = mid
        else:
            hi = mid - 1
    chunk = text[:lo].rstrip()
    # Не режем HTML-тег или HTML-сущность посередине
    last_lt = chunk.rfind("<")
    last_gt = chunk.rfind(">")
    if last_lt > last_gt:
        chunk = chunk[:last_lt].rstrip()
    last_amp = chunk.rfind("&")
    last_semi = chunk.rfind(";")
    if last_amp > last_semi and (len(chunk) - last_amp) <= 10:
        chunk = chunk[:last_amp].rstrip()
    return balance_html_tags(chunk + "...")


def _fit_channel_caption(header_text: str, body_text: str, footer_text: str, max_units: int) -> str:
    """Собирает сообщение так, чтобы шапка и ссылка в подвале сохранялись при обрезке длинного тела."""
    full_text = f"{header_text}\n\n{body_text}".strip()
    if footer_text:
        full_text = f"{full_text}\n\n{footer_text}".strip()
    if _utf16_len(full_text) <= max_units:
        return full_text
    if body_text:
        overhead = f"{header_text}\n\n\n\n{footer_text}".strip() if footer_text else header_text
        budget = max_units - _utf16_len(overhead) - 4
        if budget >= 24:
            trimmed_body = _truncate_html_to_utf16(body_text, budget)
            rebuilt = f"{header_text}\n\n{trimmed_body}".strip()
            if footer_text:
                rebuilt = f"{rebuilt}\n\n{footer_text}".strip()
            if _utf16_len(rebuilt) <= max_units:
                return rebuilt
    return _truncate_html_to_utf16(full_text, max_units)


async def _get_bot_username(bot: Bot) -> str:
    try:
        bot_info = await bot.get_me()
        uname = getattr(bot_info, "username", None) if bot_info else None
        if uname and isinstance(uname, str):
            return html.escape(uname.lstrip("@").strip() or "tgach_bot", quote=True)
    except Exception as e:
        logger.debug("news_channel_publisher get_me fallback: %s", e)
    return "tgach_bot"


async def _format_public_anon_tag(user_id: int) -> str:
    """Возвращает <code>[tag]</code> для открытых анонов и строго 'Анон' для изолированных или при сбое проверки."""
    if not user_id or user_id <= 0:
        return "Анон"
    try:
        from common.database import get_isolated_user_ids
        iso_ids = await get_isolated_user_ids([user_id]) or set()
        if user_id in iso_ids:
            return "Анон"
    except Exception as e:
        logger.warning("news_channel_publisher get_isolated_user_ids fail-closed for uid=%s: %s", user_id, e)
        return "Анон"
    return f"<code>[{html.escape(str(get_anon_id(user_id)))}]</code>"


def _build_media_group(resolved_items: list[tuple[str, object]], caption: str):
    builder = MediaGroupBuilder(caption=caption)
    for m_type, src in resolved_items:
        if m_type in ('video', 'animation'):
            builder.add_video(media=src)
        elif m_type == 'audio':
            builder.add_audio(media=src)
        elif m_type == 'document':
            builder.add_document(media=src)
        else:
            builder.add_photo(media=src)
    return builder.build()

def get_target_channels() -> tuple[int, int]:
    """
    Возвращает единый канал (news_channel_id, news_channel_id).
    Канал «Тгач Новости» полностью интегрирует в себя «Лучшее» — весь топовый контент
    (посты 4+ на /b/, 3+ на малых бордах, геты, джекпоты, апгрейды яхты Абу) публикуется в один официальный новостной канал.
    """
    primary_ch = int(os.getenv(
        "NEWS_CHANNEL_ID",
        os.getenv("BEST_CHANNEL_ID", getattr(shared_state, "NEWS_CHANNEL_ID", getattr(shared_state, "BEST_CHANNEL_ID", -1002827087363)))
    ))
    return primary_ch, primary_ch

async def _resolve_channel_media_source(bot: Bot, orig_fid: str, content: dict):
    """
    Разрешает источник медиафайла для отправки в канал.
    """
    if not orig_fid:
        return None
    try:
        from archive_manager import _resolve_media_source
        return await _resolve_media_source(bot, orig_fid, content)
    except Exception as e:
        logger.debug(f"Media source resolution fallback for {orig_fid}: {e}")
        return orig_fid

async def send_channel_content(
    bot: Bot,
    channel_id: int,
    content: dict,
    header_text: str,
    body_text: str = "",
    footer_text: str = ""
) -> Optional[int]:
    """
    Универсальная отправка контента (текст, фото, видео, GIF, аудио, альбомы) в указанный канал.
    Возвращает message_id отправленного сообщения.
    """
    if not channel_id or channel_id == 0:
        return None

    # Ограничение по длине Telegram (с сохранением целых HTML-тегов и ссылки в подвале)
    content_type = content.get("type", "text")
    ct_str = str(content_type).split('.')[-1].lower()

    if ct_str in ('photo', 'video', 'animation', 'document', 'audio', 'voice', 'sticker', 'video_note', 'media_group'):
        caption = _fit_channel_caption(header_text, body_text, footer_text, 1020)
    else:
        caption = _fit_channel_caption(header_text, body_text, footer_text, 4090)

    resolved_group_items: list[tuple[str, object]] = []
    file_id = None
    media_src = None

    # Предварительное разрешение медиаисточника (используется и в ретрае, и в plain-text fallback)
    if ct_str == 'media_group':
        media_list = content.get('media', []) or content.get('files', [])
        if media_list and isinstance(media_list, list):
            for m_item in media_list[:10]:
                fid = m_item.get('file_id') or m_item.get('tg_file_id') if isinstance(m_item, dict) else m_item
                raw_type = m_item.get('type', 'photo') if isinstance(m_item, dict) else 'photo'
                m_type = str(raw_type).split('.')[-1].lower()
                if m_type in ('voice', 'video_note', 'sticker'):
                    m_type = 'document'
                src = await _resolve_channel_media_source(bot, fid, m_item if isinstance(m_item, dict) else {})
                if src:
                    resolved_group_items.append((m_type, src))
    else:
        file_id = content.get('file_id')
        if not file_id and content.get('files'):
            files = content.get('files')
            if isinstance(files, list) and files:
                file_id = files[0].get('file_id') or files[0].get('tg_file_id') if isinstance(files[0], dict) else files[0]
        if file_id:
            media_src = await _resolve_channel_media_source(bot, file_id, content)

    async def _send_caption_reply(reply_to_id: int) -> None:
        if not caption:
            return
        try:
            await bot.send_message(
                chat_id=channel_id,
                text=caption,
                parse_mode="HTML",
                reply_to_message_id=reply_to_id,
                disable_web_page_preview=False,
            )
        except TelegramBadRequest as cap_err:
            if "can't parse entities" in str(cap_err).lower() or "find end tag" in str(cap_err).lower():
                await bot.send_message(
                    chat_id=channel_id,
                    text=clean_html_tags(caption),
                    reply_to_message_id=reply_to_id,
                )
            else:
                logger.warning(f"Failed to send caption reply for {ct_str} to channel {channel_id}: {cap_err}")

    async def _send_with_media(use_plain_text: bool = False) -> Optional[int]:
        effective_caption = clean_html_tags(caption) if use_plain_text else caption
        args = {
            "chat_id": channel_id,
            "caption": effective_caption,
        }
        if not use_plain_text:
            args["parse_mode"] = "HTML"

        # 1. Альбомы (Media Group)
        if ct_str == 'media_group' and resolved_group_items:
            group_items = _build_media_group(resolved_group_items, effective_caption)
            if group_items:
                res = await bot.send_media_group(chat_id=channel_id, media=group_items)
                return res[0].message_id if res else None

        # 2. Одиночные медиа
        if media_src:
            if ct_str == 'photo':
                res = await bot.send_photo(photo=media_src, **args)
                return res.message_id
            elif ct_str == 'video':
                res = await bot.send_video(video=media_src, **args)
                return res.message_id
            elif ct_str == 'animation':
                res = await bot.send_animation(animation=media_src, **args)
                return res.message_id
            elif ct_str == 'document':
                res = await bot.send_document(document=media_src, **args)
                return res.message_id
            elif ct_str == 'audio':
                res = await bot.send_audio(audio=media_src, **args)
                return res.message_id
            elif ct_str == 'voice':
                res = await bot.send_voice(voice=media_src, **args)
                return res.message_id
            elif ct_str == 'video_note':
                res = await bot.send_video_note(chat_id=channel_id, video_note=media_src)
                if not use_plain_text:
                    await _send_caption_reply(res.message_id)
                elif effective_caption:
                    await bot.send_message(chat_id=channel_id, text=effective_caption, reply_to_message_id=res.message_id)
                return res.message_id
            elif ct_str == 'sticker':
                res = await bot.send_sticker(chat_id=channel_id, sticker=media_src)
                if not use_plain_text:
                    await _send_caption_reply(res.message_id)
                elif effective_caption:
                    await bot.send_message(chat_id=channel_id, text=effective_caption, reply_to_message_id=res.message_id)
                return res.message_id

        # 3. Обычный текст
        msg_kwargs = {
            "chat_id": channel_id,
            "text": effective_caption,
            "disable_web_page_preview": False,
        }
        if not use_plain_text:
            msg_kwargs["parse_mode"] = "HTML"
        res = await bot.send_message(**msg_kwargs)
        return res.message_id

    for attempt in range(2):
        try:
            return await _send_with_media(use_plain_text=False)
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            logger.warning(f"Failed to post to channel {channel_id}: {e}")
            # Пробуем без форматирования HTML при ошибке парсера, сохраняя resolved media_src и тип медиа
            if "can't parse entities" in str(e).lower() or "find end tag" in str(e).lower():
                try:
                    return await _send_with_media(use_plain_text=True)
                except Exception as fallback_err:
                    logger.warning(f"Plain-text fallback failed for channel {channel_id}: {fallback_err}")
            return None
        except TelegramRetryAfter as e:
            if attempt == 0:
                delay = min(max(float(e.retry_after) + 1.0, 0.0), 5.0)
                await asyncio.sleep(delay)
                continue
            logger.warning(f"RetryAfter persisted on channel {channel_id}: retry_after={e.retry_after}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error posting to channel {channel_id}: {e}", exc_info=True)
            return None

    return None

async def publish_to_best_channel(
    bot: Bot,
    board_id: str,
    post_num: int,
    post_data: dict,
    likes_count: int
) -> bool:
    """
    Публикует пост в канал «Лучшее» при наборе порога реакций (4+ на /b/, 3+ на малых бордах).
    Гарантирует атомарную защиту от повторных пересылок.
    """
    _, best_channel_id = get_target_channels()
    if not best_channel_id or best_channel_id == 0:
        return False

    # 1. Проверяем флаг в памяти и защиту от конкурентной дублирующей отправки
    if post_data.get('forwarded_to_best'):
        return False

    content = post_data.get('content', {})
    if content.get('forwarded_to_best'):
        post_data['forwarded_to_best'] = True
        return False

    if post_num in _IN_FLIGHT_BEST_POSTS:
        return False

    _IN_FLIGHT_BEST_POSTS.add(post_num)
    try:
        # 2. Форматируем красивую карточку поста
        board_name = html.escape(str(BOARD_CONFIG.get(board_id, {}).get('name', f"/{board_id}/")))
        bot_uname = await _get_bot_username(bot)

        header_text = (
            f"🔥 <b>ГОДНОТА С /{html.escape(str(board_id))}/ — {board_name}</b> (Пост #{post_num})\n"
            f"⭐️ <b>Рейтинг:</b> +{likes_count} реакций"
        )

        raw_text = content.get('text') or content.get('caption') or ''
        sanitized_text = sanitize_html(raw_text) if raw_text else "<i>(Медиа-пост)</i>"

        # Ссылки и подвал (без тега автора и без сырого TG ID по правилу e8a1d64a)
        footer_text = f"👉 <a href=\"https://t.me/{bot_uname}?start=post_{post_num}\">Открыть пост в боте</a>"

        # 3. Отправляем в канал
        msg_id = await send_channel_content(
            bot=bot,
            channel_id=best_channel_id,
            content=content,
            header_text=header_text,
            body_text=sanitized_text,
            footer_text=footer_text
        )

        if msg_id:
            post_data['forwarded_to_best'] = True
            content['forwarded_to_best'] = True
            try:
                await add_channel_copy(post_num, best_channel_id, msg_id)
                await update_post_content(post_num, content)
                logger.info(f"✅ Post #{post_num} from /{board_id}/ successfully published to Best Channel ({best_channel_id})")
                return True
            except Exception as e:
                logger.warning(f"Failed to record best channel copy for #{post_num}: {e}")
                return True

        return False
    finally:
        _IN_FLIGHT_BEST_POSTS.discard(post_num)

async def publish_post_numeral_milestone(
    bot: Bot,
    board_id: str,
    post_num: int,
    numeral_info: dict,
    content: dict,
    author_id: int
) -> bool:
    """
    Публикует новость о красивом номере поста (квадрипл, квинт, юбилей) в канал «Тгач Новости».
    """
    news_channel_id, _ = get_target_channels()
    if not news_channel_id or news_channel_id == 0:
        return False

    label = html.escape(str(numeral_info.get('label', 'Гет')).upper())
    emojis = numeral_info.get('emojis', ('🎯', '🚀', '🔥', '🍀'))
    emoji = random.choice(emojis)
    board_name = html.escape(str(BOARD_CONFIG.get(board_id, {}).get('name', f"/{board_id}/")))

    bot_uname = await _get_bot_username(bot)

    header_text = (
        f"🎰 {emoji} <b>{label} ПОЙМАН! Пост #{post_num} на /{html.escape(str(board_id))}/</b> {emoji}\n"
        f"🏛️ <b>Раздел:</b> {board_name}\n"
        f"👤 <b>Счастливчик:</b> Аноним"
    )

    raw_text = content.get('text') or content.get('caption') or ''
    sanitized_text = sanitize_html(raw_text) if raw_text else "<i>(Без текста)</i>"

    footer_text = f"👉 <a href=\"https://t.me/{bot_uname}?start=post_{post_num}\">Перейти к посту в боте</a>"

    msg_id = await send_channel_content(
        bot=bot,
        channel_id=news_channel_id,
        content=content,
        header_text=header_text,
        body_text=sanitized_text,
        footer_text=footer_text
    )

    return bool(msg_id)

async def publish_casino_jackpot_news(
    bot: Bot,
    user_id: int,
    game_type: str,
    bet_amount: int,
    win_amount: int,
    multiplier: float,
    symbols: str = "",
    board_id: str = "b"
) -> bool:
    """
    Публикует новость о мега-заносе в казино (выигрыш от 300,000 ₪) в «Тгач Новости».
    """
    news_channel_id, _ = get_target_channels()
    if not news_channel_id or news_channel_id == 0:
        return False

    # Строгий фильтр: публикация в «Тгач Новости» только для выигрышей от 300 000 ₪ по любой из игр
    if win_amount < 300_000:
        return False

    bot_uname = await _get_bot_username(bot)
    anon_tag = await _format_public_anon_tag(user_id)

    header_text = "🎰🔥 <b>МЕГА-ЗАНОС В КАЗИНО ТГАЧА!</b> 🔥🎰"

    game_names = {
        "slots": "Слоты 777 (Однорукий бандит)",
        "coinflip": "Подбрасывание монетки (50/50)",
        "blackjack": "Блэкджек (21)",
        "roulette": "Русская рулетка",
        "dice": "PvP Кости (Дайс-Дуэль)",
        "duel": "PvP Дуэль"
    }
    game_label = html.escape(str(game_names.get(game_type, game_type.capitalize())))

    lines = [
        f"👤 <b>Игрок:</b> {anon_tag}",
        f"🎲 <b>Дисциплина:</b> {game_label}",
        f"💵 <b>Ставка:</b> <code>{bet_amount:,} ₪</code>",
        f"💰 <b>Выплата:</b> <b>+{win_amount:,} ₪</b> (<b>x{multiplier:.1f}</b>)"
    ]
    if symbols:
        lines.append(f"👑 <b>Комбинация:</b> {html.escape(str(symbols))}")

    lines.append(f"\n💬 <i>«{random.choice(_CASINO_QUOTES)}»</i>")
    body_text = "\n".join(lines)

    footer_text = f"👉 <a href=\"https://t.me/{bot_uname}?start=casino\">Испытать удачу в казино</a>"

    msg_id = await send_channel_content(
        bot=bot,
        channel_id=news_channel_id,
        content={"type": "text"},
        header_text=header_text,
        body_text=body_text,
        footer_text=footer_text
    )

    return bool(msg_id)

async def publish_abu_fund_tier_upgrade(
    bot: Bot,
    old_tier: int,
    new_tier: int,
    current_fund: int,
    target_fund: int = 1000000000
) -> bool:
    """
    Публикует новость о повышении уровня Фонда Яхты Абу в «Тгач Новости».
    """
    news_channel_id, _ = get_target_channels()
    if not news_channel_id or news_channel_id == 0:
        return False

    try:
        from abu_fund_lore import YACHT_TIERS
        tier_obj = next((t for t in YACHT_TIERS if t.tier_id == new_tier), None)
        if tier_obj is None:
            clamped_idx = max(0, min(len(YACHT_TIERS) - 1, int(new_tier)))
            tier_obj = YACHT_TIERS[clamped_idx]
        tier_title = tier_obj.name
        tier_headline = tier_obj.headline
        perks = list(tier_obj.features)
        quote = tier_obj.abu_speech
    except Exception:
        tier_title = f"Уровень Яхты {new_tier}"
        tier_headline = "Офшорный фонд успешно пополнен!"
        perks = ["Золотой унитаз", "Вертолетная площадка"]
        quote = "Слава Падишаху!"

    bot_uname = await _get_bot_username(bot)

    pct = (current_fund / target_fund * 100) if target_fund > 0 else 0
    filled_blocks = int(pct / 10)
    bar = "█" * min(filled_blocks, 10) + "░" * max(0, 10 - filled_blocks)

    header_text = "🛥️🎉 <b>КАЗНА АБУ ПОВЫСИЛА УРОВЕНЬ! НОВЫЙ РАНГ ЯХТЫ!</b> 🎉🛥️"

    lines = [
        f"🏷️ <b>Ранг судна:</b> <u>{html.escape(str(tier_title))}</u> (Тир {new_tier})",
        f"📝 <i>«{html.escape(str(tier_headline))}»</i>\n",
        "🛠️ <b>Установленное оборудование:</b>"
    ]
    for p in perks[:4]:
        lines.append(f"  • {html.escape(str(p))}")

    lines.append(f"\n💬 <b>Слово Падишаха:</b>\n<i>«{html.escape(str(quote))}»</i>\n")
    lines.append(f"📊 <b>Собрано в казну:</b> <code>{current_fund:,} ₪</code> / <code>{target_fund:,} ₪</code> ([{bar}] {pct:.2f}%)")

    body_text = "\n".join(lines)
    footer_text = f"👉 <a href=\"https://t.me/{bot_uname}?start=abu_fund\">Открыть Казну Абу</a>"

    msg_id = await send_channel_content(
        bot=bot,
        channel_id=news_channel_id,
        content={"type": "text"},
        header_text=header_text,
        body_text=body_text,
        footer_text=footer_text
    )

    return bool(msg_id)

async def publish_oligarch_raid_news(
    bot: Bot,
    user_id: int,
    tax_amount: int,
    old_balance: int,
    new_balance: int,
    category: str = "wealth_tax",
    reason: str = "Налог на сверхбогатство"
) -> bool:
    """
    Публикует новость о крупном раскулачивании / рейде ОБЭП в «Тгач Новости».
    """
    news_channel_id, _ = get_target_channels()
    if not news_channel_id or news_channel_id == 0 or tax_amount < 50000:
        return False

    bot_uname = await _get_bot_username(bot)
    anon_tag = await _format_public_anon_tag(user_id)

    header_text = "🚨⚖️ <b>СПЕЦОПЕРАЦИЯ ОБЭП: РАСКУЛАЧИВАНИЕ ОЛИГАРХА!</b> ⚖️🚨"

    lines = [
        f"👤 <b>Фигурант дела:</b> {anon_tag}",
        f"💸 <b>Изъято в казну Абу:</b> <code>-{tax_amount:,} ₪</code>",
        f"💳 <b>Остаток на счетах:</b> <code>{new_balance:,} ₪</code>",
        f"📋 <b>Основание:</b> {html.escape(str(reason))}\n",
        "💬 <i>«" + random.choice(_RAID_QUOTES) + "»</i>"
    ]
    body_text = "\n".join(lines)
    footer_text = f"👉 <a href=\"https://t.me/{bot_uname}?start=abu_fund\">Казна Абу</a>"

    msg_id = await send_channel_content(
        bot=bot,
        channel_id=news_channel_id,
        content={"type": "text"},
        header_text=header_text,
        body_text=body_text,
        footer_text=footer_text
    )

    return bool(msg_id)

async def publish_whale_safe_rare_drop(
    bot: Bot,
    user_id: int,
    tier_name: str,
    item_title: str,
    burned_to_abu: int | float,
    desc: str = ""
) -> bool:
    """
    Публикует новость о редком/престижном дропе из Сейфа Олигарха в «Тгач Новости».
    """
    news_channel_id, _ = get_target_channels()
    if not news_channel_id or news_channel_id == 0:
        return False

    bot_uname = await _get_bot_username(bot)
    anon_tag = await _format_public_anon_tag(user_id)

    header_text = "🐋💎 <b>ЛЕГЕНДАРНЫЙ ДРОП ИЗ СЕЙФА ОЛИГАРХА!</b> 💎🐋"

    lines = [
        f"👤 <b>Счастливчик:</b> {anon_tag}",
        f"🌟 <b>Тир:</b> {html.escape(str(tier_name))}",
        f"🎁 <b>Полученный трофей:</b> <b>{html.escape(str(item_title))}</b>",
        f"🔥 <b>Сожжено в Фонд Яхты Абу (70%):</b> <code>{int(burned_to_abu):,} ₪</code>",
    ]
    if desc:
        lines.append(f"📝 <i>«{html.escape(str(desc))}»</i>")
    lines.append(f"\n💬 <i>«{random.choice(_WHALE_QUOTES)}»</i>")

    body_text = "\n".join(lines)
    footer_text = f"👉 <a href=\"https://t.me/{bot_uname}?start=whale_safe\">Испытать удачу в Сейфе Китов</a>"

    msg_id = await send_channel_content(
        bot=bot,
        channel_id=news_channel_id,
        content={"type": "text"},
        header_text=header_text,
        body_text=body_text,
        footer_text=footer_text
    )

    return bool(msg_id)

