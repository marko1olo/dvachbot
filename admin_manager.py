import asyncio
import ipaddress
import json
import sys
import time
import logging

logger = logging.getLogger("admin_manager")
from aiogram.filters import Command
from bot_helpers import *
from common.bot_helpers import safe_callback_answer
from post_helpers import *
from shared_state import *
from aiogram import Router, F, types
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramForbiddenError
from html import escape as escape_html
from common.anon_identity import get_anon_id, generate_anon_name
from post_helpers import delete_user_posts
from thread_texts import thread_messages
from common.db_pool import db_lock
from common.token_generator import generate_unique_token
from common.board_config import BOARD_CONFIG
from common.database import (
    get_pool, get_post_author_by_copy, get_post_by_num, get_post_copies,
    get_post_info_by_copy, add_or_activate_user, update_user_status,
    set_system_setting, add_reaction_ban, remove_reaction_ban,
    add_spam_word, remove_spam_word, get_or_create_api_token, log_global_event
)

router = Router()
archive_admin_router = Router(name="archive_admin")

@router.message(Command("say"))
async def cmd_admin_say(message: types.Message, board_id: str | None, stream: str = 'ru'):
    """
    Отправляет сообщение от имени Администрации.
    """
    if not board_id or not is_admin(message.from_user.id, board_id):
        return
    raw_html = message.html_text or getattr(message, 'caption_html_text', None) or ""
    command_prefix = "/say"
    text_to_say = ""
    if raw_html.startswith(command_prefix):
        text_to_say = raw_html[len(command_prefix):].strip()
    elif message.caption and getattr(message, 'caption_html_text', '').startswith(command_prefix):
         text_to_say = getattr(message, 'caption_html_text', '')[len(command_prefix):].strip()
    else:
        text_to_say = raw_html.strip()
    content_type = message.content_type
    file_id = None
    if content_type in ['photo', 'video', 'animation', 'document', 'audio']:
        file_id_obj = getattr(message, content_type)[-1] if content_type == 'photo' else getattr(message, content_type)
        file_id = file_id_obj.file_id
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if not text_to_say and not file_id:
        err = "Enter text or attach media." if lang == 'en' else ("テキストを入力するかメディアを添付してください。" if lang == 'jp' else "Введите текст или прикрепите медиа.")
        await message.answer(err)
        return
    content = {
        'type': content_type if file_id else 'text',
        'is_system_message': True,
        'archive_allowed': True
    }
    if file_id:
        content['file_id'] = file_id
        content['caption'] = text_to_say
    else:
        content['text'] = text_to_say
    now_dt = datetime.now(UTC)
    pnum = await create_post(
        board_id=board_id,
        author_id=0,
        content=content,
        timestamp=now_dt.timestamp(),
        is_from_site=False, stream=stream
    )
    if pnum:
        header = await format_header(board_id, pnum, 0, is_system=True)
        if lang == 'en':
            admin_title = "ADMINISTRATION"
        elif lang == 'jp':
            admin_title = "管理部"
        else:
            admin_title = "АДМИНИСТРАЦИЯ"
        content['header'] = f"🔴 <b>{admin_title}</b> 🔴\n{header}"
        await update_post_content(pnum, content)
        async with storage_lock:
            messages_storage[pnum] = {
                'author_id': 0,
                'timestamp': now_dt,
                'content': content,
                'board_id': board_id
            }
        b_data = board_data[board_id]
        await enqueue_board_message(board_id, {
            "recipients": b_data['users']['active'],
            "content": content,
            "post_num": pnum,
            "board_id": board_id
        })
        conf_txt = f"✅ Message sent (#{pnum})" if lang == 'en' else (f"✅ 送信完了 (#{pnum})" if lang == 'jp' else f"✅ Сообщение отправлено (#{pnum})")
        sent_conf = await message.answer(conf_txt)
        spawn_task(delete_message_after_delay(sent_conf, 5))
    try: await message.delete()
    except TelegramBadRequest: pass

@router.message(Command("troll"))
async def cmd_troll_toggle(message: Message, board_id: str | None, stream: str = 'ru'):
    if not board_id or not is_admin(message.from_user.id, board_id):
        return
    target_id = None
    if message.reply_to_message:
        target_id = await get_author_id_by_reply(message)

    parts = (message.text or message.caption or "").split()
    if not target_id and len(parts) > 1:
        try:
            target_id = int(parts[1])
        except ValueError:
            import traceback; traceback.print_exc()

    if not target_id:
        await message.answer("⚠️ Ответьте на сообщение юзера или укажите его ID: <code>/troll &lt;ID&gt;</code>", parse_mode="HTML")
        return
    b_data = board_data[board_id]
    if 'troll_targets' not in b_data:
        b_data['troll_targets'] = set()

    target_anon = f"[{get_anon_id(target_id)}] (ID: <code>{target_id}</code>)"
    if target_id in b_data['troll_targets']:
        b_data['troll_targets'].remove(target_id)
        await message.answer(f"Shadow-Troll OFF for Anon {target_anon}")
    else:
        b_data['troll_targets'].add(target_id)
        await message.answer(f"Shadow-Troll ON for Anon {target_anon}")

    # Also log global event
    await log_global_event('bot', f"🤡 TROLL: Admin {message.from_user.id} toggled troll for {target_id} on {board_id}")

@router.message(Command("admin"))
async def cmd_admin(message: types.Message, board_id: str | None, stream: str = 'ru'):
    if not board_id:
        try: await message.delete()
        except TelegramBadRequest: pass
        return
    if not is_admin(message.from_user.id, board_id):
        lang = 'en' if board_id == 'int' else 'ru'
        contact_url = "https://t.me/voprosy?start=rba30"
        if lang == 'en':
            response_text = "To contact the administration, please use the button below:"
            button_text = "Contact Admin"
        else:
            response_text = "Для связи с админом используйте кнопку ниже:"
            button_text = "Связаться с админом"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=button_text, url=contact_url)]])
        try:
            await message.answer(response_text, reply_markup=keyboard)
            await message.delete()
        except Exception: pass
        return
    b_data = board_data[board_id]
    lang = 'en' if board_id == 'int' else 'ru'
    user_settings = b_data.get('user_settings', {})
    gif_ban_count = sum(1 for s in user_settings.values() if s.get('shadow_gif'))
    sticker_ban_count = sum(1 for s in user_settings.values() if s.get('shadow_sticker'))
    reaction_ban_count = len(b_data.get('reaction_banned_users', set()))
    media_ban_count = sum(1 for s in user_settings.values() if s.get('shadow_media')) # Подсчет
    lie_media_count = sum(1 for s in user_settings.values() if s.get('lie_media'))
    if lang == 'en':
        header_text = f"Admin panel for board {BOARD_CONFIG[board_id]['name']}:"
        memo_text = (
            "<b>🗒️ Command Cheatsheet:</b>\n"
            "<code>/filter ...</code> - Manage spam filter\n"
            f"<code>/togglereactions &lt;id&gt;</code> - Ban reactions ({reaction_ban_count})\n"
            f"<code>/togglegif &lt;id&gt;</code> - Shadow Ban GIFs ({gif_ban_count})\n"
            f"<code>/togglestickers &lt;id&gt;</code> - Shadow Ban Stickers ({sticker_ban_count})\n"
            f"<code>/togglemedia</code> — Бан ВСЕХ медиа ({media_ban_count})\n\n"
            f"<code>/lie &lt;id&gt;</code> - Archive media substitution ({lie_media_count})\n"
            "<code>/reactions</code> (reply) - Show who reacted"
        )
    elif lang == 'jp':
        header_text = f"{BOARD_CONFIG[board_id]['name']} の管理パネル:"
        memo_text = (
            "<b>🗒️ コマンドメモ:</b>\n"
            "<code>/filter ...</code> - スパムフィルタ管理\n"
            f"<code>/togglereactions &lt;id&gt;</code> - リアクション禁止 ({reaction_ban_count})\n"
            f"<code>/togglegif &lt;id&gt;</code> - GIFシャドウバン ({gif_ban_count})\n"
            f"<code>/togglestickers &lt;id&gt;</code> - ステッカーシャドウバン ({sticker_ban_count})\n"
            f"<code>/lie &lt;id&gt;</code> - Archive media substitution ({lie_media_count})\n"
            "<code>/reactions</code> (返信) - リアクションした人を見る"
        )
    else:
        header_text = f"Админка доски {BOARD_CONFIG[board_id]['name']}:"
        memo_text = (
            f"{header_text}\n\n"
            "<code>/ban</code>, <code>/unban</code> — Бан/Разбан\n"
            "<code>/mute [время]</code>, <code>/unmute</code> — Мут\n"
            "<code>/shadowmute [время]</code> — Теневой мут (локальный)\n"
            "<code>/gban</code>, <code>/gunban</code>, <code>/gshadowmute</code> — <b>ГЛОБАЛЬНЫЕ</b> меры\n\n"
            "<code>/del</code> — Удалить пост (и копии)\n"
            "<code>/sdel</code> — Теневое удаление (автор не видит)\n"
            "<code>/pin</code>, <code>/unpin</code> — Глобальный закреп\n\n"
            "<code>/whois [id]</code> — Досье на юзера\n"
            "<code>/id</code> — Узнать ID\n"
            f"<code>/togglegif</code> — Запрет GIF (Всего: {gif_ban_count})\n"
            f"<code>/togglestickers</code> — Запрет стикеров (Всего: {sticker_ban_count})\n\n"
            f"<code>/lie</code> — Подмена медиа архивом (Всего: {lie_media_count})\n\n"
            "<code>/say [текст]</code> — Пост от имени Админа\n"
            "<code>/ans [текст]</code> — Ответ от имени Системы (реплай)\n"
            "<code>/stop</code> — Выключить режимы (Шиза и т.д.)"
        )
    final_text = f"{header_text}\n\n{memo_text}"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data=f"stats_{board_id}"),
         InlineKeyboardButton(text="🤬 Стоп-слова", callback_data=f"filter_list_{board_id}")],
        [InlineKeyboardButton(text="🚫 Ограничения (Баны/Муты)", callback_data=f"restrictions_{board_id}")],
        [InlineKeyboardButton(text="🔒 Локдаун (ВКЛ/ВЫКЛ)", callback_data="admin_menu:lockdown")],
        [InlineKeyboardButton(text="💾 Сохранить Бэкап", callback_data="save_all")],
    ])
    await message.answer(final_text, reply_markup=keyboard, parse_mode="HTML")
    await _safe_delete_user_message(message)

@router.message(Command("lockdown"))
async def cmd_bot_lockdown(message: Message, board_id: str | None):
    if not board_id or not is_admin(message.from_user.id, board_id):
        return
    args = (message.text or message.caption or "").split()
    if len(args) < 2:
        await message.answer("Использование: `/lockdown on` или `/lockdown off`", parse_mode="Markdown")
        return
    enabled = args[1].lower() == "on"
    await set_system_setting('lockdown_enabled', "true" if enabled else "false")
    status_text = "ВКЛЮЧИЛ" if enabled else "ВЫКЛЮЧИЛ"
    await log_global_event('bot', f"🚨 LOCKDOWN: Админ {message.from_user.id} {status_text} режим бункера")
    await message.answer(f"✅ Режим бункера {'активирован' if enabled else 'деактивирован'} везде.")

@router.message(Command("togglereactions"))
async def cmd_togglereactions(message: types.Message, board_id: str | None, stream: str = 'ru'):

    if not board_id or not is_admin(message.from_user.id, board_id):
        try: await message.delete()
        except TelegramBadRequest: pass
        return
    target_id = None
    if message.reply_to_message:
        target_id = await get_author_id_by_reply(message)
    else:
        parts = (message.text or message.caption or "").split()
        if len(parts) == 2:
            try: target_id = int(parts[1])
            except ValueError: pass
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if not target_id:
        if lang == 'en':
            usage = "Usage: <code>/togglereactions &lt;user_id&gt;</code> or reply."
        elif lang == 'jp':
            usage = "使用法: <code>/togglereactions &lt;ID&gt;</code> または返信。"
        else:
            usage = "Использование: <code>/togglereactions &lt;user_id&gt;</code> или ответом на сообщение."
        await message.answer(usage, parse_mode="HTML")
        try: await message.delete()
        except TelegramBadRequest: pass
        return
    response_text = ""
    # reaction_banned_users живёт в board_data, а storage_lock охраняет
    # messages_storage — то есть здесь он был ложной зависимостью и при этом
    # удерживался через ЧЕТЫРЕ обращения к БД (add/remove_reaction_ban и два
    # log_global_event). Под локом оставлено только само переключение
    # множества: оно должно быть атомарным, чтобы два админа одновременно не
    # получили противоположные результаты. Запись в БД — уже без лока.
    async with storage_lock:
        banned_set = board_data[board_id].setdefault('reaction_banned_users', set())
        now_allowed = target_id in banned_set
        if now_allowed:
            banned_set.remove(target_id)
        else:
            banned_set.add(target_id)
    if now_allowed:
        await remove_reaction_ban(target_id, board_id)
        await log_global_event('bot', f"🎭 REAC_OK: Админ {message.from_user.id} РАЗРЕШИЛ реакции для {target_id} на /{board_id}/")
        target_anon = f"<b>[{get_anon_id(target_id)}]</b> (ID: <code>{target_id}</code>)"
        if lang == 'en':
            response_text = f"✅ Anon {target_anon} can now use reactions again."
        elif lang == 'jp':
            response_text = f"✅ アノン {target_anon} のリアクション禁止を解除しました。"
        else:
            response_text = f"✅ Анон {target_anon} теперь снова может ставить реакции."
    else:
        await add_reaction_ban(target_id, board_id)
        await log_global_event('bot', f"🎭 REAC_BAN: Админ {message.from_user.id} ЗАПРЕТИЛ реакции для {target_id} на /{board_id}/")
        target_anon = f"<b>[{get_anon_id(target_id)}]</b> (ID: <code>{target_id}</code>)"
        if lang == 'en':
            response_text = f"🚫 Anon {target_anon} is now banned from using reactions."
        elif lang == 'jp':
            response_text = f"🚫 アノン {target_anon} のリアクションを禁止しました。"
        else:
            response_text = f"🚫 Анону {target_anon} теперь запрещено ставить реакции."
    try:
        await message.answer(response_text, parse_mode="HTML")
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        import traceback; traceback.print_exc()

@router.message(Command("reactions"))
async def cmd_reactions(message: types.Message, board_id: str | None, stream: str = 'ru'):

    if not board_id or not is_admin(message.from_user.id, board_id):
        try: await message.delete()
        except TelegramBadRequest: pass
        return
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if not message.reply_to_message:
        if lang == 'en': msg = "Reply to a message to use this: <code>/reactions</code>"
        elif lang == 'jp': msg = "返信して使ってください: <code>/reactions</code>"
        else: msg = "⚠️ Ответьте на сообщение, чтобы посмотреть реакции: <code>/reactions</code>"
        await message.answer(msg, parse_mode="HTML")
        try: await message.delete()
        except TelegramBadRequest: pass
        return
    post_num = None
    reactions_data = {}
    async with storage_lock:
        lookup_key = (message.chat.id, message.reply_to_message.message_id)
        post_num = message_to_post.get(lookup_key)
    if not post_num:
        info = await get_post_info_by_copy(message.chat.id, message.reply_to_message.message_id)
        if info: post_num = info[0]
    if post_num:
        if post_num not in messages_storage:
            db_post = await get_post_by_num(post_num)
            if db_post:
                content_dict = db_post['content'] if isinstance(db_post['content'], dict) else {}
                reactions_dict = content_dict.get('reactions', {'users': {}})
                async with storage_lock:
                    messages_storage[post_num] = {
                        'author_id': db_post['author_id'],
                        'timestamp': datetime.fromtimestamp(db_post['timestamp'], UTC) if isinstance(db_post['timestamp'], (int, float)) else db_post['timestamp'],
                        'content': content_dict,
                        'reactions': reactions_dict,
                        'board_id': db_post['board_id'],
                        'thread_id': db_post.get('thread_id')
                    }
        post_data = messages_storage.get(post_num, {})
        reactions_obj = post_data.get('reactions') or post_data.get('content', {}).get('reactions') or {}
        reactions_data = reactions_obj.get('users', {})
    if not post_num:
        if lang == 'en': err = "Post not found in DB."
        elif lang == 'jp': err = "データベースに投稿が見つかりません。"
        else: err = "Не удалось найти этот пост в базе."
        try: await message.answer(err); await message.delete()
        except TelegramBadRequest: pass
        return
    if not reactions_data:
        if lang == 'en': msg = f"Post #{post_num} has no reactions yet."
        elif lang == 'jp': msg = f"投稿 #{post_num} にはまだリアクションがありません。"
        else: msg = f"На пост #{post_num} еще нет реакций."
        try: await message.answer(msg); await message.delete()
        except TelegramBadRequest: pass
        return
    if lang == 'en': header = f"<b>Reactions to post #{post_num}:</b>\n\n"
    elif lang == 'jp': header = f"<b>投稿 #{post_num} へのリアクション:</b>\n\n"
    else: header = f"<b>Реакции на пост #{post_num}:</b>\n\n"
    lines = []
    sorted_reactors = sorted(reactions_data.items(), key=lambda x: str(x[0]))
    MAX_USERS_TO_SHOW = 50
    for user_id, emoji_list in sorted_reactors[:MAX_USERS_TO_SHOW]:
        safe_emojis_str = escape_html("".join(emoji_list))
        try:
            uid_int = int(user_id)
        except (ValueError, TypeError):
            uid_int = 0

        if 770100001 <= uid_int <= 770199999:
            anon_idx = uid_int - 770100000
            if lang == 'en':
                lines.append(f"• 🕶 Anon #{anon_idx}: {safe_emojis_str}")
            elif lang == 'jp':
                lines.append(f"• 🕶 名無し #{anon_idx}: {safe_emojis_str}")
            else:
                lines.append(f"• 🕶 Аноним #{anon_idx}: {safe_emojis_str}")
        else:
            anon_tag = escape_html(get_anon_id(uid_int, stream=lang)) if uid_int else escape_html(str(user_id))
            if lang == 'en':
                lines.append(f"• 🕶 Anon [{anon_tag}]: {safe_emojis_str}")
            elif lang == 'jp':
                lines.append(f"• 🕶 アノン [{anon_tag}]: {safe_emojis_str}")
            else:
                lines.append(f"• 🕶 Анон [{anon_tag}]: {safe_emojis_str}")
    response_text = header + "\n".join(lines)
    if len(sorted_reactors) > MAX_USERS_TO_SHOW:
        diff = len(sorted_reactors) - MAX_USERS_TO_SHOW
        if lang == 'en': footer = f"\n<i>...and {diff} more users.</i>"
        elif lang == 'jp': footer = f"\n<i>...他 {diff} ユーザー。</i>"
        else: footer = f"\n<i>...и еще {diff} пользователей.</i>"
        response_text += footer
    try:
        await message.answer(response_text, parse_mode="HTML")
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        import traceback; traceback.print_exc()

@router.message(Command("filter"))
async def cmd_filter(message: types.Message, board_id: str | None, stream: str = 'ru'):

    if not board_id or not is_admin(message.from_user.id, board_id):
        try: await message.delete()
        except TelegramBadRequest: pass
        return
    b_data = board_data[board_id]
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    parts = (message.text or message.caption or "").split(maxsplit=2)
    subcommand = parts[1].lower() if len(parts) > 1 else "help"
    b_data.setdefault('spam_filter_words', set())
    if subcommand == "list":
        spam_words = b_data.get('spam_filter_words', set())
        if not spam_words:
            if lang == 'en': resp = "Filter list is empty."
            elif lang == 'jp': resp = "フィルターリストは空です。"
            else: resp = "Список стоп-слов для этой доски пуст."
        else:
            sorted_words = sorted(list({str(w).strip().lower() for w in spam_words if str(w).strip()}))
            word_list = "\n".join([f"• <code>{escape_html(word)}</code>" for word in sorted_words])
            board_name = BOARD_CONFIG.get(board_id, {}).get('name', board_id)
            if lang == 'en':
                resp = f"<b>Stop-words on {board_name}:</b>\n\n{word_list}"
            elif lang == 'jp':
                resp = f"<b>{board_name} のNGワード:</b>\n\n{word_list}"
            else:
                resp = f"<b>Текущие стоп-слова на доске {board_name}:</b>\n\n{word_list}"
        await message.answer(resp, parse_mode="HTML")
    elif subcommand == "add":
        if len(parts) < 3 or not parts[2].strip():
            if lang == 'en': txt = "Usage: <code>/filter add &lt;word&gt;</code>"
            elif lang == 'jp': txt = "使用法: <code>/filter add &lt;単語&gt;</code>"
            else: txt = "Использование: <code>/filter add &lt;слово&gt;</code>"
            await message.answer(txt, parse_mode="HTML")
        else:
            word_to_add = parts[2].strip().lower()
            if len(word_to_add) < 2:
                if lang == 'en': err = "Word too short."
                elif lang == 'jp': err = "単語が短すぎます。"
                else: err = "Слово слишком короткое."
                await message.answer(err)
                return
            if await add_spam_word(board_id, word_to_add):
                b_data.setdefault('spam_filter_words', set()).add(word_to_add)
                try:
                    from common.spam_filter import _spam_filter_words
                    _spam_filter_words[board_id].add(word_to_add)
                except Exception as _sf_err:
                    logger.warning(f"[cmd_filter] Failed to sync added spam word to RAM ({board_id}): {_sf_err}")
                if lang == 'en': msg = f"✅ Added '<code>{escape_html(word_to_add)}</code>'."
                elif lang == 'jp': msg = f"✅ '<code>{escape_html(word_to_add)}</code>' を追加しました。"
                else: msg = f"✅ Слово '<code>{escape_html(word_to_add)}</code>' добавлено."
                await message.answer(msg, parse_mode="HTML")
            else:
                await message.answer("❌ DB Error.")
    elif subcommand in ("remove", "del", "delete", "rm"):
        if len(parts) < 3 or not parts[2].strip():
            if lang == 'en': txt = "Usage: <code>/filter remove &lt;word&gt;</code>"
            elif lang == 'jp': txt = "使用法: <code>/filter remove &lt;単語&gt;</code>"
            else: txt = "Использование: <code>/filter remove &lt;слово&gt;</code>"
            await message.answer(txt, parse_mode="HTML")
        else:
            word_to_remove = parts[2].strip().lower()
            removed = await remove_spam_word(board_id, word_to_remove)
            b_data.setdefault('spam_filter_words', set()).discard(word_to_remove)
            try:
                from common.spam_filter import _spam_filter_words
                _spam_filter_words[board_id].discard(word_to_remove)
            except Exception as _sf_err:
                logger.warning(f"[cmd_filter] Failed to sync removed spam word from RAM ({board_id}): {_sf_err}")
            if removed:
                if lang == 'en': msg = f"🗑 Removed '<code>{escape_html(word_to_remove)}</code>'."
                elif lang == 'jp': msg = f"🗑 '<code>{escape_html(word_to_remove)}</code>' を削除しました。"
                else: msg = f"🗑 Слово '<code>{escape_html(word_to_remove)}</code>' удалено."
                await message.answer(msg, parse_mode="HTML")
            else:
                if lang == 'en': msg = "ℹ️ Word not found."
                elif lang == 'jp': msg = "ℹ️ リストに見つかりません。"
                else: msg = "ℹ️ Слово не найдено."
                await message.answer(msg)
    else:
        if lang == 'en':
            usage = (
                "<b>Spam Filter Management:</b>\n"
                "<code>/filter list</code> - Show list\n"
                "<code>/filter add &lt;word&gt;</code> - Add\n"
                "<code>/filter remove &lt;word&gt;</code> - Remove"
            )
        elif lang == 'jp':
            usage = (
                "<b>スパムフィルタ管理:</b>\n"
                "<code>/filter list</code> - リスト表示\n"
                "<code>/filter add &lt;単語&gt;</code> - 追加\n"
                "<code>/filter remove &lt;単語&gt;</code> - 削除"
            )
        else:
            usage = (
                "<b>Управление спам-фильтром:</b>\n"
                "<code>/filter list</code> - Показать текущие стоп-слова\n"
                "<code>/filter add &lt;слово&gt;</code> - Добавить слово\n"
                "<code>/filter remove &lt;слово&gt;</code> - Удалить слово"
            )
        await message.answer(usage, parse_mode="HTML")
    try: await message.delete()
    except TelegramBadRequest: pass

@router.callback_query(F.data == "save_all")
async def admin_save_all(callback: types.CallbackQuery):

    is_any_admin = any(is_admin(callback.from_user.id, b_id) for b_id in BOARDS)
    if not is_any_admin:
        try: await callback.answer("Access denied", show_alert=True)
        except Exception: pass
        return
    user_lang = callback.from_user.language_code or 'en'
    is_ru = 'ru' in user_lang or 'uk' in user_lang or 'be' in user_lang
    start_txt = "Запуск внепланового бэкапа БД..." if is_ru else "Starting manual DB backup..."
    try:
        await callback.answer(start_txt)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    try:
        db = await get_pool()
        await db.execute("PRAGMA wal_checkpoint(PASSIVE);")
        print("💾 [Manual Backup] WAL Checkpoint выполнен.")
    except Exception as e:
        print(f"⚠️ Ошибка чекпоинта перед бэкапом: {e}")

    success = await git_commit_and_push_db()
    if is_ru:
        response_text = "✅ База данных успешно сохранена в GitHub." if success else "❌ Ошибка при создании бэкапа. См. логи."
    else:
        response_text = "✅ Database successfully pushed to GitHub." if success else "❌ Backup failed. Check logs."
    if isinstance(callback.message, types.Message):
        try:
            await callback.message.edit_text(response_text)
        except TelegramBadRequest:
            await callback.message.answer(response_text)

@router.callback_query(F.data.startswith("stats_"))
async def admin_stats_board(callback: types.CallbackQuery):
    try:
        board_id = callback.data.split("_")[1]
    except IndexError: return
    if not is_admin(callback.from_user.id, board_id):
        try: await callback.answer("Access denied", show_alert=True)
        except Exception: pass
        return
    if not isinstance(callback.message, types.Message):
        try: await callback.answer()
        except Exception: pass
        return
    b_data = board_data[board_id]
    lang = 'en' if board_id == 'int' else 'ru'
    if lang == 'en':
        stats_text = (
            f"Stats for {BOARD_CONFIG[board_id]['name']}:\n\n"
            f"Active users: {len(b_data['users']['active'])}\n"
            f"Banned: {len(b_data['users']['banned'])}\n"
            f"Queue size: {message_queues[board_id].qsize()}"
        )
        back_txt = "⬅️ Back"
    else:
        stats_text = (
            f"Статистика доски {BOARD_CONFIG[board_id]['name']}:\n\n"
            f"Активных: {len(b_data['users']['active'])}\n"
            f"Забаненных: {len(b_data['users']['banned'])}\n"
            f"В очереди: {message_queues[board_id].qsize()}"
        )
        back_txt = "⬅️ Назад"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=back_txt, callback_data=f"admin_main_{board_id}")]
    ])
    try:
        await callback.message.edit_text(stats_text, reply_markup=keyboard)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    try: await callback.answer()
    except TelegramBadRequest: pass

@router.callback_query(F.data.startswith("restrictions_"))
async def admin_restrictions_board(callback: types.CallbackQuery, board_id: str | None, stream: str = 'ru'): # Добавлены аргументы board_id и stream

    if not board_id:
        try:
            board_id = callback.data.split("_")[1]
        except IndexError: return
    if not is_admin(callback.from_user.id, board_id):
        await callback.answer("Отказано в доступе", show_alert=True)
        return
    if not isinstance(callback.message, types.Message):
        await callback.answer()
        return
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    b_data = board_data[board_id]
    now = datetime.now(UTC)
    text_parts = [f"<b>Список ограничений на доске {BOARD_CONFIG[board_id]['name']}:</b>"]
    banned_users = b_data['users']['banned']
    if banned_users:
        banned_list = "\n".join([f"  • Анон <code>[{get_anon_id(uid)}]</code> (<code>{uid}</code>)" for uid in sorted(list(banned_users))])
        if lang == 'en': header = "\n<u>🚫 Banned forever:</u>"
        elif lang == 'jp': header = "\n<u>🚫 永久BAN:</u>"
        else: header = "\n<u>🚫 Забанены навсегда:</u>"
        text_parts.append(f"{header}\n{banned_list}")
    active_mutes = {uid: expiry for uid, expiry in b_data['mutes'].items() if expiry > now}
    if active_mutes:
        mute_lines = []
        for uid, expiry in sorted(active_mutes.items(), key=lambda item: item[1]):
            remaining = expiry - now
            hours, remainder = divmod(remaining.total_seconds(), 3600)
            minutes, _ = divmod(remainder, 60)
            time_left_str = f"{int(hours)}ч {int(minutes)}м"
            mute_lines.append(f"  • Анон <code>[{get_anon_id(uid)}]</code> (<code>{uid}</code>, осталось: {time_left_str})")
        mutes_list = "\n".join(mute_lines)
        if lang == 'en': header = "\n<u>🔇 Muted:</u>"
        elif lang == 'jp': header = "\n<u>🔇 ミュート中:</u>"
        else: header = "\n<u>🔇 В муте:</u>"
        text_parts.append(f"{header}\n{mutes_list}")
    active_shadow_mutes = {uid: expiry for uid, expiry in b_data['shadow_mutes'].items() if expiry > now}
    if active_shadow_mutes:
        shadow_mute_lines = []
        for uid, expiry in sorted(active_shadow_mutes.items(), key=lambda item: item[1]):
            remaining = expiry - now
            hours, remainder = divmod(remaining.total_seconds(), 3600)
            minutes, _ = divmod(remainder, 60)
            time_left_str = f"{int(hours)}ч {int(minutes)}м"
            shadow_mute_lines.append(f"  • Анон <code>[{get_anon_id(uid)}]</code> (<code>{uid}</code>, осталось: {time_left_str})")
        shadow_mutes_list = "\n".join(shadow_mute_lines)
        text_parts.append(f"\n<u>👻 Полный теневой мут:</u>\n{shadow_mutes_list}")
    gif_banned_users = []
    user_settings = b_data.get('user_settings', {})
    for uid, settings in user_settings.items():
        if settings.get('shadow_gif'):
            gif_banned_users.append(uid)
    if gif_banned_users:
        gif_list = "\n".join([f"  • Анон <code>[{get_anon_id(uid)}]</code> (<code>{uid}</code>)" for uid in sorted(gif_banned_users)])
        text_parts.append(f"\n<u>👾 Теневой бан GIF:</u>\n{gif_list}")
    sticker_banned_users = []
    for uid, settings in user_settings.items():
        if settings.get('shadow_sticker'):
            sticker_banned_users.append(uid)
    if sticker_banned_users:
        sticker_list = "\n".join([f"  • Анон <code>[{get_anon_id(uid)}]</code> (<code>{uid}</code>)" for uid in sorted(sticker_banned_users)])
        text_parts.append(f"\n<u>🃏 Теневой бан Стикеров:</u>\n{sticker_list}")
    media_banned_users = []
    for uid, settings in user_settings.items():
        if settings.get('shadow_media'):
            media_banned_users.append(uid)
    if media_banned_users:
        media_list = "\n".join([f"  • Анон <code>[{get_anon_id(uid)}]</code> (<code>{uid}</code>)" for uid in sorted(media_banned_users)])
        text_parts.append(f"\n<u>🔇 Теневой бан Медиа (только текст):</u>\n{media_list}")
    lie_media_users = []
    for uid, settings in user_settings.items():
        if settings.get('lie_media'):
            lie_media_users.append(uid)
    if lie_media_users:
        lie_list = "\n".join([f"  • Анон <code>[{get_anon_id(uid)}]</code> (<code>{uid}</code>)" for uid in sorted(lie_media_users)])
        text_parts.append(f"\n<u>🎭 Archive media substitution:</u>\n{lie_list}")
    if len(text_parts) == 1:
        final_text = f"На доске {BOARD_CONFIG[board_id]['name']} нет активных ограничений."
    else:
        final_text = "\n".join(text_parts)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data=f"admin_main_{board_id}")]
    ])
    try:
        await callback.message.edit_text(final_text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            print(f"Ошибка обновления списка ограничений: {e}")
    await callback.answer()

@router.callback_query(F.data.startswith("filter_list_"))
async def admin_filter_list(callback: types.CallbackQuery):

    try:
        board_id = callback.data.split("_")[-1]
    except IndexError: return
    if not is_admin(callback.from_user.id, board_id):
        try: await callback.answer("Access denied", show_alert=True)
        except Exception: pass
        return
    b_data = board_data[board_id]
    spam_words = b_data.get('spam_filter_words', set())
    lang = 'en' if board_id == 'int' else 'ru'
    if lang == 'en':
        header = f"<b>🤬 Stop-words ({len(spam_words)}):</b>"
        instr = (
            "\n\n<b>📝 How to manage:</b>\n"
            "• Add: <code>/filter add word</code>\n"
            "• Del: <code>/filter remove word</code>\n"
            "<i>(Write commands in chat)</i>"
        )
        empty_txt = "\n\n<i>List is empty. Filter disabled.</i>"
        back_txt = "⬅️ Back"
    else:
        header = f"<b>🤬 Фильтр стоп-слов ({len(spam_words)} шт):</b>"
        instr = (
            "\n\n<b>📝 Как управлять:</b>\n"
            "• Добавить: <code>/filter add слово</code>\n"
            "• Удалить: <code>/filter remove слово</code>\n"
            "<i>(Писать команды в чат)</i>"
        )
        empty_txt = "\n\n<i>Список пуст. Фильтр отключен.</i>"
        back_txt = "⬅️ Назад в меню"
    if not spam_words:
        list_text = empty_txt
    else:
        sorted_words = sorted(list(spam_words))
        words_display = ", ".join([f"<code>{escape_html(w)}</code>" for w in sorted_words])
        list_text = f"\n\n{words_display}"
    final_text = f"{header}{list_text}{instr}"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=back_txt, callback_data=f"admin_main_{board_id}")]
    ])
    try:
        await callback.message.edit_text(final_text, parse_mode="HTML", reply_markup=keyboard)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    try: await callback.answer()
    except TelegramBadRequest: pass

@router.callback_query(F.data.startswith("reaction_bans_"))
async def admin_reaction_bans(callback: types.CallbackQuery):

    try:
        board_id = callback.data.split("_")[-1]
    except IndexError: return
    if not is_admin(callback.from_user.id, board_id):
        try: await callback.answer("Access denied", show_alert=True)
        except Exception: pass
        return
    b_data = board_data[board_id]
    lang = 'en' if board_id == 'int' else 'ru'
    banned_users = b_data.get('reaction_banned_users', set())
    board_name = BOARD_CONFIG[board_id]['name']
    if not banned_users:
        if lang == 'en':
            response_text = f"No users are banned from reacting on {board_name}."
        elif lang == 'jp':
            response_text = f"{board_name} でリアクション禁止のユーザーはいません。"
        else:
            response_text = f"На доске {board_name} нет пользователей с запретом на реакции."
    else:
        sorted_banned = sorted(list(banned_users))
        user_list = "\n".join([f"  • Анон <code>[{get_anon_id(uid)}]</code>" for uid in sorted_banned])
        if lang == 'en':
            response_text = f"<b>🚫 Users banned from reacting on {board_name}:</b>\n\n{user_list}"
        elif lang == 'jp':
            response_text = f"<b>🚫 {board_name} でリアクション禁止のユーザー:</b>\n\n{user_list}"
        else:
            response_text = f"<b>🚫 Пользователи с запретом на реакции на доске {board_name}:</b>\n\n{user_list}"
    back_txt = "⬅️ Back" if lang == 'en' else ("⬅️ 戻る" if lang == 'jp' else "⬅️ Назад в меню")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=back_txt, callback_data=f"admin_main_{board_id}")]
    ])
    try:
        await callback.message.edit_text(response_text, parse_mode="HTML", reply_markup=keyboard)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass
    try: await callback.answer()
    except TelegramBadRequest: pass

@router.callback_query(F.data.startswith("admin_main_"))
async def admin_back_to_main(callback: types.CallbackQuery):

    try:
        board_id = callback.data.split("_")[2]
    except IndexError: return
    if not is_admin(callback.from_user.id, board_id):
        try: await callback.answer("Нет прав", show_alert=True)
        except Exception: pass
        return
    b_data = board_data[board_id]
    lang = 'en' if board_id == 'int' else 'ru'
    user_settings = b_data.get('user_settings', {})
    gif_ban_count = sum(1 for s in user_settings.values() if s.get('shadow_gif'))
    sticker_ban_count = sum(1 for s in user_settings.values() if s.get('shadow_sticker'))
    reaction_ban_count = len(b_data.get('reaction_banned_users', set()))
    media_ban_count = sum(1 for s in user_settings.values() if s.get('shadow_media'))
    lie_media_count = sum(1 for s in user_settings.values() if s.get('lie_media'))
    board_name = BOARD_CONFIG[board_id]['name']
    if lang == 'en':
        header_text = f"Admin panel for board {board_name}:"
        memo_text = (
            "<b>🗒️ Command Cheatsheet:</b>\n"
            "<code>/filter ...</code> - Manage spam filter\n"
            f"<code>/togglereactions &lt;id&gt;</code> - Ban reactions ({reaction_ban_count})\n"
            f"<code>/togglegif &lt;id&gt;</code> - Shadow Ban GIFs ({gif_ban_count})\n"
            f"<code>/togglestickers &lt;id&gt;</code> - Shadow Ban Stickers ({sticker_ban_count})\n"
            f"<code>/togglemedia &lt;id&gt;</code> - Shadow Ban Media ({media_ban_count})\n"
            f"<code>/lie &lt;id&gt;</code> - Archive media substitution ({lie_media_count})\n"
            "<code>/reactions</code> (reply) - Show who reacted"
        )
        btn_stats = "📊 Stats"
        btn_filter = "🤬 Filter"
        btn_restr = "🚫 Restrictions"
        btn_backup = "💾 Backup"
    elif lang == 'jp': # На всякий случай
        header_text = f"{board_name} 管理パネル:"
        memo_text = (
            "<b>🗒️ コマンド:</b>\n"
            "<code>/filter ...</code> - フィルタ管理\n"
            f"<code>/togglereactions &lt;id&gt;</code> - リアクション禁止 ({reaction_ban_count})\n"
            f"<code>/togglegif &lt;id&gt;</code> - GIF禁止 ({gif_ban_count})\n"
            f"<code>/togglestickers &lt;id&gt;</code> - スタンプ禁止 ({sticker_ban_count})\n"
            f"<code>/togglemedia &lt;id&gt;</code> - メディア禁止 ({media_ban_count})\n"
            f"<code>/lie &lt;id&gt;</code> - Archive media substitution ({lie_media_count})\n"
            "<code>/reactions</code> (返信) - リアクションした人を見る"
        )
        btn_stats = "📊 統計"
        btn_filter = "🤬 フィルタ"
        btn_restr = "🚫 制限"
        btn_backup = "💾 保存"
    else:
        header_text = f"Админка доски {board_name}:"
        memo_text = (
            f"{header_text}\n\n"
            "<code>/ban</code>, <code>/unban</code> — Бан/Разбан\n"
            "<code>/mute [время]</code>, <code>/unmute</code> — Мут\n"
            "<code>/shadowmute [время]</code> — Теневой мут\n"
            "<code>/gban</code>, <code>/gunban</code> — ГЛОБАЛЬНО\n\n"
            "<code>/del</code>, <code>/sdel</code> — Удаление\n"
            "<code>/pin</code>, <code>/unpin</code> — Закреп\n\n"
            "<code>/whois [id]</code> — Досье\n"
            f"<code>/togglegif</code> — Бан GIF ({gif_ban_count})\n"
            f"<code>/togglestickers</code> — Бан стикеров ({sticker_ban_count})\n\n"
            f"<code>/lie</code> — Подмена медиа архивом ({lie_media_count})\n\n"
            "<code>/say</code>, <code>/ans</code> — Ответы\n"
            "<code>/stop</code> — Стоп режимы"
        )
        btn_stats = "📊 Статистика"
        btn_filter = "🤬 Стоп-слова"
        btn_restr = "🚫 Ограничения (Баны/Муты)"
        btn_backup = "💾 Сохранить Бэкап"
    final_text = f"{header_text}\n\n{memo_text}"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=btn_stats, callback_data=f"stats_{board_id}"),
         InlineKeyboardButton(text=btn_filter, callback_data=f"filter_list_{board_id}")],
        [InlineKeyboardButton(text=btn_restr, callback_data=f"restrictions_{board_id}")],
        [InlineKeyboardButton(text=btn_backup, callback_data="save_all")],
    ])
    try:
        await callback.message.edit_text(final_text, reply_markup=keyboard, parse_mode="HTML")
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
             print(f"Admin menu update error: {e}")
    try:
        await callback.answer()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass

async def get_author_id_by_reply(msg: types.Message) -> int | None:
    if not msg.reply_to_message:
        return None
    target_chat_id = msg.reply_to_message.chat.id
    reply_mid = msg.reply_to_message.message_id
    lookup_key = (target_chat_id, reply_mid)
    async with storage_lock:
        post_num = message_to_post.get(lookup_key)
        if post_num and post_num in messages_storage:
            return messages_storage[post_num].get("author_id")
    if not post_num:
        info = await get_post_info_by_copy(target_chat_id, reply_mid)
        if info:
            post_num = info[0]
    if post_num:
        db_post = await get_post_by_num(post_num)
        if db_post and 'author_id' in db_post:
            return db_post['author_id']
    db_author_id = await get_post_author_by_copy(target_chat_id, reply_mid)
    if db_author_id is not None:
        return db_author_id
    return None

@router.message(Command("id"))
async def cmd_get_id(message: types.Message, board_id: str | None, stream: str = 'ru'):

    if not board_id: return
    if not is_admin(message.from_user.id, board_id):
        await message.delete()
        return
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    target_id = message.from_user.id
    if lang == 'en': info_header = "🆔 <b>Info about you:</b>\n\n"
    elif lang == 'jp': info_header = "🆔 <b>あなたについて:</b>\n\n"
    else: info_header = "🆔 <b>Информация о вас:</b>\n\n"
    if message.reply_to_message:
        replied_author_id = None
        replied_author_id = await get_author_id_by_reply(message)
        if replied_author_id == 0:
            msg = "ℹ️ System message (bot)." if lang == 'en' else ("ℹ️ システムメッセージ（ボット）。" if lang == 'jp' else "ℹ️ Вы ответили на системное сообщение (автор: бот).")
            await message.answer(msg)
            await message.delete()
            return
        if replied_author_id:
            target_id = replied_author_id
            if lang == 'en': info_header = "🆔 <b>User Info:</b>\n\n"
            elif lang == 'jp': info_header = "🆔 <b>ユーザー情報:</b>\n\n"
            else: info_header = "🆔 <b>Информация о пользователе:</b>\n\n"
    try:
        from common.anon_identity import get_anon_id
        user_chat_info = await message.bot.get_chat(target_id)
        info = info_header
        info += f"Anon ID: <b>[{get_anon_id(target_id)}]</b>\n"
        info += f"Telegram ID: <code>{target_id}</code>\n"
        if user_chat_info.first_name:
            name_lbl = "Name" if lang == 'en' else ("名前" if lang == 'jp' else "Имя")
            info += f"{name_lbl}: {escape_html(user_chat_info.first_name)}\n"
        if user_chat_info.last_name:
            sname_lbl = "Surname" if lang == 'en' else ("名字" if lang == 'jp' else "Фамилия")
            info += f"{sname_lbl}: {escape_html(user_chat_info.last_name)}\n"
        if user_chat_info.username:
            info += f"Username: @{user_chat_info.username}\n"
        b_data = board_data[board_id]
        status_lbl = f"Status on {BOARD_CONFIG[board_id]['name']}" if lang == 'en' else (f"{BOARD_CONFIG[board_id]['name']} でのステータス" if lang == 'jp' else f"Статус на доске {BOARD_CONFIG[board_id]['name']}")
        if target_id in b_data['users']['banned']:
            info += f"\n⛔️ {status_lbl}: BANNED"
        elif target_id in b_data['users']['active']:
            info += f"\n✅ {status_lbl}: Active"
        else:
            info += f"\nℹ️ {status_lbl}: Inactive"
        if message.chat.type != "private":
            try:
                await message.bot.send_message(message.from_user.id, info, parse_mode="HTML")
                await message.answer(f"🔒 Информация об аноне <b>[{get_anon_id(target_id)}]</b> отправлена админу в ЛС.", parse_mode="HTML")
            except Exception:
                group_safe_info = info_header + f"Anon ID: <b>[{get_anon_id(target_id)}]</b>\n"
                group_safe_info += f"\nℹ️ {status_lbl}: " + ("BANNED" if target_id in b_data['users']['banned'] else ("Active" if target_id in b_data['users']['active'] else "Inactive"))
                await message.answer(group_safe_info, parse_mode="HTML")
        else:
            await message.answer(info, parse_mode="HTML")
    except (TelegramBadRequest, TelegramForbiddenError):
        if message.chat.type == "private":
            msg = f"Anon ID: <b>[{get_anon_id(target_id)}]</b> (ID: <code>{target_id}</code>)"
        else:
            msg = f"Anon ID: <b>[{get_anon_id(target_id)}]</b>"
        await message.answer(msg, parse_mode="HTML")
    except Exception:
        if message.chat.type == "private":
            msg = f"Anon ID: <b>[{get_anon_id(target_id)}]</b> (ID: <code>{target_id}</code>)"
        else:
            msg = f"Anon ID: <b>[{get_anon_id(target_id)}]</b>"
        await message.answer(msg, parse_mode="HTML")
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass

@router.message(Command("ban"))
async def cmd_ban(message: types.Message, board_id: str | None, stream: str = 'ru'):
    if not board_id or not is_admin(message.from_user.id, board_id): return
    target_id = None
    if message.reply_to_message:
        target_id = await get_author_id_by_reply(message)
    parts = (message.text or message.caption or "").split()
    if len(parts) == 2:
        try: target_id = int(parts[1])
        except ValueError: pass
    if not target_id:
        await message.answer("Нужно ответить на сообщение или указать ID: <code>/ban &lt;id&gt;</code>", parse_mode="HTML")
        return

    anon_name = generate_anon_name(target_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔥 Да, сжечь!", callback_data=f"admin_action:ban:{target_id}:{board_id}:0"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="admin_action:cancel:0:0:0")
        ]
    ])
    await message.answer(f"⚠️ Вы уверены, что хотите забанить <b>{anon_name}</b> (Анон-ID: <code>[{get_anon_id(target_id)}]</code>) и снести его последние посты?", parse_mode="HTML", reply_markup=kb)
    try: await message.delete()
    except Exception: pass

async def execute_ban(bot, message, target_id: int, board_id: str, admin_id: int):
    deleted_posts = await delete_user_posts(bot, target_id, 5, board_id)
    await log_global_event('bot', f"🔨 BAN: Мод {admin_id} забанил {target_id} на /{board_id}/ (удалено {deleted_posts} пст)")
    async with storage_lock:
        b_data = board_data[board_id]
        b_data['users']['banned'].add(target_id)
        b_data['users']['active'].discard(target_id)
        caches_to_clean = [
            b_data['last_activity'], b_data['last_texts'], b_data['last_stickers'],
            b_data['last_animations'], b_data['last_audios'], b_data['spam_violations'],
            b_data['spam_tracker'], b_data['last_user_msgs'], b_data['message_counter'],
            b_data['user_state'], b_data['mutes'], b_data['shadow_mutes']
        ]
        if 'user_settings' in b_data:
             b_data['user_settings'].pop(target_id, None)
        for cache in caches_to_clean:
            cache.pop(target_id, None)
    await update_user_status(target_id, board_id, 'banned')
    lang = 'en' if board_id == 'int' else 'ru'
    board_name = BOARD_CONFIG[board_id]['name']
    anon_name = generate_anon_name(target_id)
    if lang == 'en':
        response_text = f"✅ Faggot <b>{anon_name}</b> has been banned from {board_name}.\nDeleted posts: {deleted_posts}"
    else:
        response_text = f"✅ Хуесос <b>{anon_name}</b> забанен на доске {board_name}\nУдалено его постов: {deleted_posts}"
    await message.edit_text(response_text, parse_mode="HTML")
    await send_moderation_notice(target_id, "ban", board_id, deleted_posts=deleted_posts)

@router.message(Command("wipe", "вайп", "сжечь", "потереть"))
async def cmd_wipe(message: types.Message, board_id: str | None, stream: str = 'ru'):
    if not board_id or not is_admin(message.from_user.id, board_id): return
    command_args = (message.text or message.caption or "").split()[1:]
    target_id = None
    duration_str = "1h"

    if message.reply_to_message:
        target_id = await get_author_id_by_reply(message)
        if not target_id:
            # Fallback: Extract post_num from replied message text / caption
            reply_text = message.reply_to_message.text or message.reply_to_message.caption or ""
            import re
            match = re.search(r'(?:Post\s*№?|№|#|>>)\s*(\d+)', reply_text, re.IGNORECASE)
            if match:
                p_num = int(match.group(1))
                db_p = await get_post_by_num(p_num)
                if db_p and 'author_id' in db_p:
                    target_id = db_p['author_id']
        if not target_id:
            # Fallback 2: Check ChannelCopies
            try:
                db = await get_pool()
                async with db.execute("SELECT p.author_id FROM ChannelCopies cc JOIN Posts p ON cc.post_num = p.post_num WHERE cc.channel_id = ? AND cc.message_id = ?", (message.reply_to_message.chat.id, message.reply_to_message.message_id)) as cursor:
                    row = await cursor.fetchone()
                    if row:
                        target_id = row[0]
            except Exception as _cc_err:
                logger.warning(f"[cmd_wipe] ChannelCopies target lookup failed ({board_id}): {_cc_err}")
        if command_args: duration_str = command_args[0]
    elif command_args:
        raw_target = command_args[0].lstrip('#').strip()
        if raw_target.isascii() and raw_target.isdecimal():
            val = int(raw_target)
            db_p = await get_post_by_num(val)
            if db_p and 'author_id' in db_p:
                target_id = db_p['author_id']
            else:
                target_id = val
            if len(command_args) > 1: duration_str = command_args[1]
        else:
            await message.answer("❌ Invalid User ID or Post Number.")
            return

    if not target_id:
        lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
        if lang == 'en':
            msg = "Usage: <code>/wipe [time]</code> (reply to post) or <code>/wipe &lt;post_num|user_id&gt; [time]</code>\nExamples: <code>/wipe 30m</code>, <code>/wipe 2h</code>, <code>/wipe 1d</code>, <code>/wipe all</code>"
        else:
            msg = "Использование: <code>/wipe [время]</code> (в ответ на пост) или <code>/wipe &lt;post_num|user_id&gt; [время]</code>\nПримеры: <code>/wipe 30m</code>, <code>/wipe 2h</code>, <code>/wipe 1d</code>, <code>/wipe all</code>"
        await message.answer(msg, parse_mode="HTML")
        return

    duration_str = duration_str.lower().replace(" ", "")
    if duration_str in ["all", "все", "всё", "весь"]:
        minutes = 525600  # 1 year
    elif duration_str.endswith("m") and duration_str[:-1].isascii() and duration_str[:-1].isdecimal():
        minutes = int(duration_str[:-1])
    elif duration_str.endswith("h") and duration_str[:-1].isascii() and duration_str[:-1].isdecimal():
        minutes = int(duration_str[:-1]) * 60
    elif duration_str.endswith("d") and duration_str[:-1].isascii() and duration_str[:-1].isdecimal():
        minutes = int(duration_str[:-1]) * 60 * 24
    else:
        try: minutes = int(duration_str)
        except Exception: minutes = 60

    anon_name = generate_anon_name(target_id)
    time_label = f"{minutes} минут" if minutes < 60 else (f"{minutes//60}ч" if minutes < 1440 else (f"{minutes//1440}д" if minutes < 500000 else "за ВСЁ время"))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔥 Да, сжечь!", callback_data=f"admin_action:wipe:{target_id}:{board_id}:{minutes}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="admin_action:cancel:0:0:0")
        ]
    ])
    await message.answer(f"⚠️ Вы уверены, что хотите вайпнуть посты <b>{anon_name}</b> (Анон-ID: <code>[{get_anon_id(target_id)}]</code>) на /{board_id}/ {time_label}?\n<i>(После подтверждения автору будет выдан теневой мут минимум на 1ч)</i>", parse_mode="HTML", reply_markup=kb)
    try: await message.delete()
    except Exception: pass

async def execute_wipe(bot, message, target_id: int, board_id: str, admin_id: int, minutes: int):
    try: await message.edit_text("⏳ Сжигаю посты (процесс запущен, может занять несколько минут)...", parse_mode="HTML")
    except Exception: pass

    # Ensure 1-hour shadowmute in DB
    smute_seconds = max(3600, minutes * 60)
    try:
        from common.database import update_shadow_mute
        await update_shadow_mute(user_id=target_id, board_id=board_id, duration_seconds=smute_seconds, reason='wipe')
    except Exception as e:
        print(f"⚠️ Error ensuring shadowmute in execute_wipe: {e}")

    deleted_count = await delete_user_posts(bot, target_id, minutes, board_id)
    await log_global_event('bot', f"🧹 WIPE: Мод {admin_id} удалил {deleted_count} постов юзера {target_id} на /{board_id}/ (глубина {minutes}м, шедоумут {smute_seconds}с)")
    anon_name = generate_anon_name(target_id)
    lang = 'en' if board_id == 'int' else 'ru'
    time_label = f"{minutes}m" if minutes < 60 else (f"{minutes//60}h" if minutes < 1440 else (f"{minutes//1440}d" if minutes < 500000 else "ALL"))
    if lang == 'en':
        text = f"🧹 Posts by <b>{anon_name}</b> ({time_label}) were wiped.\nTotal deleted: <b>{deleted_count}</b>\n👻 User shadowmuted for at least 1h."
    else:
        text = f"🧹 Посты от <b>{anon_name}</b> ({time_label}) удалены.\nСнесено постов и копий: <b>{deleted_count}</b>\n👻 Автору выдан шедоумут минимум на 1 час."
    await message.edit_text(text, parse_mode="HTML")

@router.callback_query(F.data.startswith("admin_action:"))
async def on_admin_action(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) < 2:
        await callback.answer("Ошибка данных")
        return
    action = parts[1]

    if action == "cancel":
        if isinstance(callback.message, types.Message):
            try:
                await callback.message.delete()
            except Exception:
                pass
        try: await callback.answer("Отменено")
        except Exception: pass
        return

    if len(parts) < 4:
        await callback.answer("Ошибка формата данных")
        return

    target_id = int(parts[2])
    board_id = parts[3]
    admin_id = callback.from_user.id

    if not is_admin(admin_id, board_id):
        await callback.answer("Нет прав", show_alert=True)
        return

    if action == "ban":
        await callback.answer("Баним...")
        await execute_ban(callback.bot, callback.message, target_id, board_id, admin_id)
    elif action == "wipe":
        if len(parts) < 5 or not (parts[4].isascii() and parts[4].isdecimal()):
            await callback.answer("Ошибка: не указано время вайпа")
            return
        minutes = int(parts[4])
        await callback.answer("Вайпаем...")
        await execute_wipe(callback.bot, callback.message, target_id, board_id, admin_id, minutes)


@router.callback_query(F.data.startswith("snitch:"))
async def on_snitch_action(callback: types.CallbackQuery):
    await handle_snitch_callback(callback)


async def handle_snitch_callback(callback: types.CallbackQuery):
    """
    Автостукач (Auto-Snitch): обработка решений администратора в 1 клик.
    Формат callback_data: snitch:<action>:<user_id>:<board_id>:<post_num>
    Actions:
      - ban: сжечь и забанить (забанить юзера + снести посты за 24 часа)
      - mute: подтвердить шедоумут на 24 часа на всех досках
      - media: навсегда запретить медиа (shadow_ban_media = 1, Text-only)
      - pardon: ошибка/оправдать (снять муты, разбанить, разблокировать медиа, очистить страйки)
    """
    data = callback.data or ""
    parts = data.split(":")
    if len(parts) < 5:
        await safe_callback_answer(callback, "⚠️ Ошибка формата данных Автостукача", show_alert=True)
        return

    action = parts[1]
    try:
        target_id = int(parts[2])
    except ValueError:
        await safe_callback_answer(callback, "⚠️ Неверный ID нарушителя", show_alert=True)
        return

    if target_id <= 0:
        await safe_callback_answer(callback, "⚠️ Невозможно применить к анонимному пользователю сайта (author_id=0)", show_alert=True)
        return

    board_id = parts[3] or 'b'
    try:
        post_num = int(parts[4]) if parts[4] else 0
    except ValueError:
        post_num = 0

    admin_id = callback.from_user.id
    from bot_helpers import is_admin
    from site_tgach.admin_config import ADMIN_IDS

    if not (is_admin(admin_id, board_id) or admin_id in ADMIN_IDS):
        await safe_callback_answer(callback, "⛔ У вас нет прав администратора!", show_alert=True)
        return

    if action == "pardon" and target_id == admin_id:
        await safe_callback_answer(callback, "⛔ Нельзя размутить самого себя через Автостукача.", show_alert=True)
        return

    action_title = ""
    alert_feedback = ""

    mute_presets = {
        "mute1h": (3600, "snitch_confirmed_mute_1h", "Выдал шедоумут 1ч", "Шедоумут на 1 час выдан на всех досках"),
        "mute": (86400, "snitch_confirmed_mute_24h", "Подтвердил мут 24ч", "Шедоумут на 24 часа подтверждён на всех досках"),
        "mute24h": (86400, "snitch_confirmed_mute_24h", "Подтвердил мут 24ч", "Шедоумут на 24 часа подтверждён на всех досках"),
        "mute7d": (7 * 86400, "snitch_confirmed_mute_7d", "Выдал шедоумут 7д", "Шедоумут на 7 дней выдан на всех досках"),
    }

    if action in ("burn30d", "ban"):
        from common.spam_filter import apply_shadow_mute_multi_boards
        deleted_count = 0
        try:
            from post_helpers import delete_user_posts
            deleted_count = await delete_user_posts(callback.bot, target_id, 1440, 'all')
        except Exception as del_err:
            logger.warning(f"[Auto-Snitch] Failed to delete user posts for {target_id}: {del_err}")

        duration = 30 * 86400  # 30 дней шедоумут (без бана)
        await apply_shadow_mute_multi_boards(
            user_id=target_id,
            board_ids=list(BOARDS),
            duration_seconds=duration,
            reason="snitch_burn_shadow_30d"
        )
        await log_global_event('bot', f"🔥 SNITCH BURN+MUTE 30D: Мод {admin_id} снёс {deleted_count} пст и выдал шедоумут 30д нарушителю {target_id} на всех досках")
        action_title = "Сжёг посты и выдал мут 30д"
        alert_feedback = f"Снесено постов: {deleted_count}, выдан шедоумут на 30 дней"

    elif action in mute_presets:
        from common.spam_filter import apply_shadow_mute_multi_boards
        duration, reason_tag, action_title, alert_feedback = mute_presets[action]
        await apply_shadow_mute_multi_boards(
            user_id=target_id,
            board_ids=list(BOARDS),
            duration_seconds=duration,
            reason=reason_tag
        )
        await log_global_event('bot', f"👻 SNITCH MUTE ({duration}s): Мод {admin_id} — {action_title} для {target_id} на всех досках")

    elif action == "media":
        from common.db_pool import get_pool, db_transaction
        db = await get_pool()
        async with db_transaction(db):
            await db.execute(
                "UPDATE Users SET shadow_ban_media = 1 WHERE user_id = ?",
                (target_id,)
            )
        for b in BOARDS:
            if b in board_data:
                u_set = board_data[b].setdefault('user_settings', {}).setdefault(target_id, {})
                u_set['shadow_media'] = True
        await log_global_event('bot', f"🔇 SNITCH MEDIA: Мод {admin_id} запретил медиа (Text-only) нарушителю {target_id}")
        action_title = "Запретил медиа (Text-only)"
        alert_feedback = "Медиа навсегда запрещены для нарушителя"

    elif action == "pardon":
        now_mono = time.monotonic()
        pardon_cache = getattr(handle_snitch_callback, "_pardon_debounce", None)
        if pardon_cache is None:
            pardon_cache = {}
            handle_snitch_callback._pardon_debounce = pardon_cache
        if len(pardon_cache) > 256:
            stale_keys = [k for k, ts in pardon_cache.items() if now_mono - ts > 60.0]
            for sk in stale_keys:
                pardon_cache.pop(sk, None)
        pardon_key = (admin_id, target_id, post_num)
        last_pardon_ts = pardon_cache.get(pardon_key, 0.0)
        if last_pardon_ts and (now_mono - last_pardon_ts) < 30.0:
            await safe_callback_answer(callback, "⏳ Уже оправдан только что.", show_alert=False)
            if isinstance(callback.message, types.Message):
                try:
                    await callback.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            return
        pardon_cache[pardon_key] = now_mono

        from common.database import add_or_activate_user, remove_global_mute
        from common.spam_filter import clear_in_memory_shadow_mutes
        from extreme_defense_engine import clear_user_extreme_strikes
        from common.db_pool import get_pool, db_transaction

        # 1. Снимаем глобальный мут, кэш быстрого фильтра и муты со всех досок
        clear_in_memory_shadow_mutes(target_id)
        await remove_global_mute(target_id)

        # 2. Снимаем теневые ограничения во всех кэшах в памяти
        async with storage_lock:
            for b in list(BOARDS) + ['ALL']:
                b_data = board_data.get(b)
                if b_data:
                    if 'mutes' in b_data:
                        b_data['mutes'].pop(target_id, None)
                    if 'shadow_mutes' in b_data:
                        b_data['shadow_mutes'].pop(target_id, None)
                    if 'users' in b_data:
                        b_data['users']['banned'].discard(target_id)
                        b_data['users']['active'].add(target_id)
                    u_set = b_data.get('user_settings', {}).get(target_id)
                    if u_set:
                        u_set['shadow_media'] = False
                        u_set['shadow_gif'] = False
                        u_set['shadow_sticker'] = False
        await add_or_activate_user(target_id, board_id)

        # 3. В транзакции SQLite сбрасываем cursed_until = 0, теневые запреты медиа/гиф/стикеров,
        #    а также восстанавливаем пост (auto_censure), снимаем BannedHashes и ip_blacklist для post_num
        db = await get_pool()
        unbanned_ip = ""
        unbanned_ips_list: list[str] = []
        restored_post_content = False
        strike_fids_for_pardon = set()
        strike_ips_for_pardon = set()
        async with db_transaction(db):
            # Gather file_ids & IPs recorded on target user's extreme_strikes BEFORE clearing them,
            # because execute_extreme_lockdown hard-deletes offending Posts rows!
            async with db.execute(
                "SELECT active_items FROM Users WHERE user_id = ?",
                (target_id,),
            ) as u_cur:
                for (raw_ai,) in await u_cur.fetchall():
                    if not raw_ai:
                        continue
                    try:
                        ai_dict = json.loads(raw_ai)
                    except Exception:
                        continue
                    if not isinstance(ai_dict, dict):
                        continue
                    for st in ai_dict.get("extreme_strikes", []) or []:
                        if not isinstance(st, dict):
                            continue
                        st_pnum = int(st.get("post_num", 0) or 0)
                        if post_num <= 0 or st_pnum == post_num:
                            st_fid = st.get("file_id")
                            if st_fid:
                                strike_fids_for_pardon.add(str(st_fid))
                            for extra_fid in st.get("file_ids") or []:
                                if extra_fid:
                                    strike_fids_for_pardon.add(str(extra_fid))
                            st_ip = st.get("ip")
                            if st_ip:
                                strike_ips_for_pardon.add(str(st_ip).strip())
                            for extra_ip in st.get("ips") or []:
                                if extra_ip:
                                    strike_ips_for_pardon.add(str(extra_ip).strip())

            await db.execute(
                "UPDATE Users SET cursed_until = 0, shadow_ban_media = 0, shadow_ban_gif = 0, shadow_ban_sticker = 0, nsfw_spoiler = 0 WHERE user_id = ?",
                (target_id,)
            )
            candidate_fids = set(strike_fids_for_pardon)
            candidate_ips = {ip for ip in strike_ips_for_pardon if ip}
            if post_num > 0:
                async with db.execute(
                    "SELECT author_id, content, is_shadow, ip FROM Posts WHERE post_num = ? LIMIT 1",
                    (post_num,),
                ) as p_cur:
                    p_row = await p_cur.fetchone()
                if p_row and p_row[0] is not None and int(p_row[0]) == target_id:
                    raw_content, is_shadow_val, raw_ip = p_row[1], p_row[2], p_row[3]
                    content_dict = {}
                    content_changed = False
                    if raw_content:
                        try:
                            parsed = json.loads(raw_content)
                            if isinstance(parsed, dict):
                                content_dict = parsed
                        except Exception:
                            content_dict = {}
                    if content_dict.get("is_censored"):
                        content_dict["is_censored"] = False
                        content_changed = True
                        restored_post_content = True

                    if is_shadow_val and content_changed:
                        await db.execute(
                            "UPDATE Posts SET is_shadow = 0, content = ? WHERE post_num = ?",
                            (json.dumps(content_dict, ensure_ascii=False), post_num),
                        )
                    elif is_shadow_val:
                        await db.execute(
                            "UPDATE Posts SET is_shadow = 0 WHERE post_num = ?",
                            (post_num,),
                        )
                    elif content_changed:
                        await db.execute(
                            "UPDATE Posts SET content = ? WHERE post_num = ?",
                            (json.dumps(content_dict, ensure_ascii=False), post_num),
                        )

                    async with db.execute(
                        "SELECT original_file_id, thumbnail_file_id FROM PostFiles WHERE post_num = ?",
                        (post_num,),
                    ) as pf_cur:
                        for orig_fid, thumb_fid in await pf_cur.fetchall():
                            if orig_fid:
                                candidate_fids.add(str(orig_fid))
                            if thumb_fid:
                                candidate_fids.add(str(thumb_fid))
                    for key in ("file_id", "thumbnail_id"):
                        fid_val = content_dict.get(key)
                        if fid_val:
                            candidate_fids.add(str(fid_val))

                    cand_post_ip = str(raw_ip or "").strip()
                    if cand_post_ip:
                        candidate_ips.add(cand_post_ip)

            valid_public_ips: list[str] = []
            for cand_ip in sorted(candidate_ips):
                try:
                    ip_obj = ipaddress.ip_address(cand_ip)
                    mapped = ip_obj.ipv4_mapped if isinstance(ip_obj, ipaddress.IPv6Address) else None
                    if (not ip_obj.is_loopback) and (mapped is None or not mapped.is_loopback):
                        valid_public_ips.append(cand_ip)
                except ValueError:
                    continue

            if valid_public_ips:
                unbanned_ips_list = valid_public_ips
                unbanned_ip = valid_public_ips[0]
                valid_set = set(valid_public_ips)
                async with db.execute(
                    "SELECT value FROM SystemSettings WHERE key = 'ip_blacklist' LIMIT 1"
                ) as bl_cur:
                    bl_row = await bl_cur.fetchone()
                if bl_row and bl_row[0]:
                    tokens = [tok.strip() for tok in str(bl_row[0]).split(",") if tok.strip()]
                    filtered = [tok for tok in tokens if tok not in valid_set]
                    if len(filtered) != len(tokens):
                        await db.execute(
                            "INSERT INTO SystemSettings (key, value) VALUES ('ip_blacklist', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (",".join(filtered),),
                        )

            if candidate_fids:
                fid_list = sorted(candidate_fids)
                fid_ph = ",".join("?" for _ in fid_list)
                sha_candidates = set()
                async with db.execute(
                    f"SELECT sha256 FROM FileRegistry WHERE file_id IN ({fid_ph}) OR thumbnail_id IN ({fid_ph})",
                    fid_list + fid_list,
                ) as fr_cur:
                    for (raw_sha,) in await fr_cur.fetchall():
                        if not raw_sha:
                            continue
                        s_sha = str(raw_sha)
                        sha_candidates.add(s_sha)
                        base_sha = s_sha.split("_")[0]
                        if len(base_sha) >= 16:
                            sha_candidates.add(base_sha)
                if sha_candidates:
                    sha_list = sorted(sha_candidates)
                    sha_ph = ",".join("?" for _ in sha_list)
                    await db.execute(
                        f"DELETE FROM BannedHashes WHERE hash_value IN ({sha_ph})",
                        sha_list,
                    )

        if restored_post_content and post_num in messages_storage:
            cached_content = messages_storage[post_num].get("content")
            if isinstance(cached_content, dict):
                cached_content["is_censored"] = False
                cached_content.pop("deepcheck_temp_shadow", None)

        if unbanned_ips_list:
            sec_mod = sys.modules.get("site_tgach.security")
            if sec_mod is None:
                try:
                    import site_tgach.security as sec_mod
                except Exception as sec_err:
                    logger.debug(f"[Auto-Snitch Pardon] site_tgach.security unavailable: {sec_err}")
            if sec_mod is not None and hasattr(sec_mod, "IP_BAN_LIST"):
                for ub_ip in unbanned_ips_list:
                    sec_mod.IP_BAN_LIST.pop(ub_ip, None)

            site_main_mod = sys.modules.get("site_tgach.main")
            get_cached = getattr(site_main_mod, "get_setting_cached", None) if site_main_mod is not None else None
            if get_cached is not None and hasattr(get_cached, "cache_clear"):
                try:
                    get_cached.cache_clear()
                except Exception:
                    pass

        # 4. Снимаем народный мут (votemute) и очищаем unbribable_votemute_until со всех досок
        try:
            from votemute_engine import lift_unbribable_folk_mute
            for b in BOARDS:
                await lift_unbribable_folk_mute(target_id, b, db=db)
        except Exception as vm_pardon_err:
            logger.warning(f"Error lifting votemute in snitch pardon: {vm_pardon_err}")

        # 5. Очищаем страйки экстремального контента по всем доскам
        await clear_user_extreme_strikes(target_id, 'ALL')
        await log_global_event('bot', f"🔓 SNITCH PARDON: Мод {admin_id} оправдал и размутил {target_id}")
        action_title = "Оправдал и размутил (Ложная тревога)"
        alert_feedback = "Пользователь оправдан, муты сняты, медиа разблокированы"

    else:
        await safe_callback_answer(callback, f"Неизвестное действие: {action}", show_alert=True)
        return

    admin_username = callback.from_user.username
    admin_ref = f"@{admin_username}" if admin_username else f"Модератор [{get_anon_id(admin_id)}]"

    msg = callback.message
    if isinstance(msg, types.Message):
        raw_html = getattr(msg, "html_text", None)
        raw_text = getattr(msg, "text", None)
        raw_cap = getattr(msg, "caption", None)
        old_text = (
            raw_html if isinstance(raw_html, str) and raw_html
            else (raw_text if isinstance(raw_text, str) and raw_text else (raw_cap if isinstance(raw_cap, str) else ""))
        )
        cleaned_text = (
            old_text
            .replace("<i>Выберите действие одной кнопкой:</i>", "")
            .replace("<i>Медиа скрыто под спойлером. Нажми для проверки и выбери действие:</i>", "")
            .strip()
        )
        decision_banner = f"✅ <b>Решение принято:</b> {action_title} админом {admin_ref}"
        updated_text = f"{cleaned_text}\n\n{decision_banner}".strip() if cleaned_text else decision_banner

        is_media_msg = (
            isinstance(getattr(msg, "photo", None), (list, tuple))
            or (isinstance(raw_cap, str) and not isinstance(raw_text, str))
        )
        if is_media_msg:
            caption_payload = updated_text if len(updated_text) <= 1020 else decision_banner[:1020]
            try:
                await msg.edit_caption(caption=caption_payload, parse_mode="HTML", reply_markup=None)
            except Exception as edit_err:
                if "message is not modified" not in str(edit_err).lower():
                    logger.warning(f"[handle_snitch_callback] Failed to edit caption: {type(edit_err).__name__}: {edit_err}")
                    try:
                        await msg.edit_caption(caption=decision_banner[:1020], parse_mode="HTML", reply_markup=None)
                    except Exception:
                        try:
                            await msg.edit_reply_markup(reply_markup=None)
                        except Exception:
                            pass
        else:
            text_payload = updated_text if len(updated_text) <= 4000 else decision_banner
            try:
                await msg.edit_text(text_payload, parse_mode="HTML", reply_markup=None)
            except Exception as edit_err:
                if "message is not modified" not in str(edit_err).lower():
                    logger.warning(f"[handle_snitch_callback] Failed to edit message: {type(edit_err).__name__}: {edit_err}")
                    try:
                        await msg.edit_reply_markup(reply_markup=None)
                    except Exception:
                        pass

    try:
        await safe_callback_answer(callback, alert_feedback or f"Действие выполнено: {action_title}", show_alert=False)
    except Exception:
        pass

@router.message(Command("restrict_anime"))
async def cmd_restrict_anime(message: Message, board_id: str | None, stream: str = 'ru'):
    if not board_id or not is_admin(message.from_user.id, board_id):
        return

    target_id = None
    args = (message.text or message.caption or "").split()
    if message.reply_to_message:
        target_id = await get_author_id_by_reply(message)
    elif len(args) > 1 and args[1].isdecimal():
        # isdecimal, не isdigit — см. пояснение в cmd_random_media
        target_id = int(args[1])

    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')

    if not target_id:
        msg = "Usage: <code>/restrict_anime &lt;id&gt;</code> or reply." if lang != 'ru' else "Использование: <code>/restrict_anime &lt;id&gt;</code> или ответ на сообщение."
        await message.answer(msg, parse_mode="HTML")
        return

    b_data = board_data[board_id]
    async with storage_lock:
        if target_id in b_data['anime_strict_limits']:
            b_data['anime_strict_limits'].remove(target_id)
            action_log = "REMOVED FROM STRICT LIMITS"
            target_anon = f"<b>[{get_anon_id(target_id)}]</b> (ID: <code>{target_id}</code>)"
            if lang == 'en':
                res = f"✅ Anon {target_anon} removed from strict anime limits."
            elif lang == 'jp':
                res = f"✅ アノン {target_anon} のアニメリミットを解除しました。"
            else:
                res = f"✅ С анона {target_anon} снято жесткое ограничение на аниме."
        else:
            b_data['anime_strict_limits'].add(target_id)
            action_log = "ADDED TO STRICT LIMITS (10/day)"
            target_anon = f"<b>[{get_anon_id(target_id)}]</b> (ID: <code>{target_id}</code>)"
            if lang == 'en':
                res = f"🚫 Anon {target_anon} now restricted to 10 anime images per 24h."
            elif lang == 'jp':
                res = f"🚫 アノン {target_anon} に1日10枚の制限をかけました。"
            else:
                res = f"🚫 Анону {target_anon} установлено ограничение: 10 картинок в сутки."

    await log_global_event('bot', f"🛡️ ANIME_LIMIT: Админ {message.from_user.id} {action_log} для {target_id} на /{board_id}/")
    await message.answer(res, parse_mode="HTML")
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError, Exception):
        pass

@router.message(Command("shadowmute_threads"))
async def cmd_shadowmute_threads(message: Message, board_id: str | None, stream: str = 'ru'):

    if not board_id or not is_admin(message.from_user.id, board_id) or board_id not in THREAD_BOARDS:
        await message.delete()
        return
    args = (message.text or message.caption or "").split()[1:]
    target_id = None
    duration_str = "10m"
    if message.reply_to_message:
        target_id = await get_author_id_by_reply(message)
        if args: duration_str = args[0]
    elif args:
        try:
            target_id = int(args[0])
            if len(args) > 1: duration_str = args[1]
        except ValueError: pass
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if not target_id:
        if lang == 'en':
            usage = "Usage: <code>/shadowmute_threads &lt;user_id&gt; [time]</code> or reply."
        elif lang == 'jp':
            usage = "使用法: <code>/shadowmute_threads &lt;user_id&gt; [時間]</code> または返信。"
        else:
            usage = "Использование: <code>/shadowmute_threads &lt;user_id&gt; [время]</code> или ответ на сообщение."
        await message.answer(usage, parse_mode="HTML")
        return
    try:
        duration_str = duration_str.lower().replace(" ", "")
        if duration_str.endswith("m"): total_seconds = int(duration_str[:-1]) * 60
        elif duration_str.endswith("h"): total_seconds = int(duration_str[:-1]) * 3600
        elif duration_str.endswith("d"): total_seconds = int(duration_str[:-1]) * 86400
        else: total_seconds = int(duration_str) * 60
    except (ValueError, AttributeError):
        await message.answer("❌ Error format. Ex: 10m, 2h, 1d" if lang == 'en' else "❌ Неверный формат. Примеры: 10m, 2h, 1d")
        await message.delete()
        return
    expires_ts = time.time() + total_seconds
    b_data = board_data[board_id]
    threads_data = b_data.get('threads_data', {})
    for thread_info in threads_data.values():
        thread_info.setdefault('local_shadow_mutes', {})[target_id] = expires_ts
    phrases = thread_messages.get(lang, {}).get('shadowmute_threads_success', ["Shadowmuted in threads."])
    response_text = random.choice(phrases).format(
        user_id=f"[{get_anon_id(target_id)}]",
        duration=str(int(total_seconds / 60))
    )
    await message.answer(response_text)
    await message.delete()

@router.message(Command("deletethread", "delthread", "delete_thread"))
async def cmd_delete_thread(message: Message, board_id: str | None, stream: str = 'ru'):
    """
    Удаляет тред: помечает архивным в БД и вычищает из RAM.

    Команда объявлена в админском меню (setup_bot_commands), а рабочая
    delete_thread_atomic существовала без единого вызова — админ видел
    /deletethread в меню, но она ничего не делала. Здесь связаны обе части:
    archive_thread_in_db даёт персистентность (иначе тред вернулся бы после
    рестарта из таблицы Threads), delete_thread_atomic убирает его из памяти
    и возвращает читателей на главную.
    """
    if not board_id or not is_admin(message.from_user.id, board_id) or board_id not in THREAD_BOARDS:
        try:
            await message.delete()
        except TelegramBadRequest:
            import traceback; traceback.print_exc()
        return

    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    args = (message.text or message.caption or "").split()[1:]
    b_data = board_data[board_id]
    threads_data = b_data.get('threads_data', {})

    # Без аргумента удаляем тред, в котором админ сейчас находится.
    thread_id = args[0].lstrip('#') if args else None
    if not thread_id:
        location = b_data.get('user_state', {}).get(message.from_user.id, {}).get('location', 'main')
        if location and location != 'main':
            thread_id = str(location)

    if not thread_id:
        if lang == 'en':
            usage = "Usage: <code>/deletethread &lt;thread_id&gt;</code>, or run it inside the thread."
        elif lang == 'jp':
            usage = "使用法: <code>/deletethread &lt;thread_id&gt;</code>、またはスレッド内で実行。"
        else:
            usage = "Использование: <code>/deletethread &lt;id треда&gt;</code>, либо вызови внутри треда."
        await message.answer(usage, parse_mode="HTML")
        return

    thread_info = threads_data.get(thread_id)
    if not thread_info:
        if lang == 'en':
            not_found = f"❌ Thread <code>{escape_html(thread_id)}</code> not found on this board."
        elif lang == 'jp':
            not_found = f"❌ スレッド <code>{escape_html(thread_id)}</code> はこの板に存在しません。"
        else:
            not_found = f"❌ Тред <code>{escape_html(thread_id)}</code> не найден на этой доске."
        await message.answer(not_found, parse_mode="HTML")
        return

    title = thread_info.get('title') or thread_id
    posts_count = len(thread_info.get('posts', []))

    # Сначала персистентно: если упадём после очистки RAM, тред не должен
    # «воскреснуть» активным при следующем старте.
    try:
        from common.database import archive_thread_in_db
        await archive_thread_in_db(int(thread_id))
    except (TypeError, ValueError):
        print(f"⚠️ [/deletethread] thread_id '{thread_id}' не приводится к int, пропускаю запись в БД.")
    except Exception as e:
        print(f"⛔ [/deletethread] Не удалось архивировать тред #{thread_id} в БД: {e}")
        if lang == 'en':
            await message.answer("❌ DB error, thread left untouched.")
        else:
            await message.answer("❌ Ошибка БД, тред не тронут.")
        return

    await delete_thread_atomic(
        message.bot, board_id, thread_id,
        notify_users=True, initiator_id=message.from_user.id
    )

    if lang == 'en':
        done = f"🗑 Thread <b>{escape_html(str(title))}</b> (<code>{escape_html(thread_id)}</code>) deleted, {posts_count} posts purged."
    elif lang == 'jp':
        done = f"🗑 スレッド <b>{escape_html(str(title))}</b> (<code>{escape_html(thread_id)}</code>) を削除しました（{posts_count} レス）。"
    else:
        done = f"🗑 Тред <b>{escape_html(str(title))}</b> (<code>{escape_html(thread_id)}</code>) удалён, вычищено постов: {posts_count}."
    await message.answer(done, parse_mode="HTML")
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass

@router.message(Command("sdel", "swipe"))
async def cmd_sdel(message: types.Message, board_id: str | None, stream: str = 'ru'):
    """
    "Теневое" удаление поста. Удаляет все копии сообщения, кроме
    копии у автора оригинального поста. Доступно только админам.
    """
    if not board_id or not is_admin(message.from_user.id, board_id):
        try: await message.delete()
        except TelegramBadRequest: pass
        return
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if not message.reply_to_message:
        if lang == 'en': msg = "Reply to a message to use this: <code>/sdel</code>"
        elif lang == 'jp': msg = "返信して使ってください: <code>/sdel</code>"
        else: msg = "⚠️ Ответьте на сообщение, которое хотите тихо удалить: <code>/sdel</code>"
        await message.answer(msg, parse_mode="HTML")
        await message.delete()
        return
    post_info = await get_post_info_by_copy(message.chat.id, message.reply_to_message.message_id)
    if not post_info:
        err = "Post not found in DB." if lang == 'en' else "Не удалось найти исходный пост в базе данных."
        await message.answer(err)
        await message.delete()
        return
    post_num, author_id = post_info
    all_copies = await get_post_copies(post_num)
    from archive_manager import delete_post_from_all_channels
    from common.database import get_all_channel_copies
    channel_copies = await get_all_channel_copies(post_num)
    if not all_copies and not channel_copies:
        err = f"No copies found for #{post_num}." if lang == 'en' else f"Не найдено отправленных копий для поста #{post_num}."
        await message.answer(err)
        await message.delete()
        return
    wait_txt = "🧹 Сношу посты этого юзера..." if lang != 'en' else "🧹 Wiping posts..."
    wait_msg = await message.answer(wait_txt)
    tasks = []
    for recipient_id, message_id in (all_copies or []):
        if recipient_id != author_id:
            task = message.bot.delete_message(recipient_id, message_id)
            tasks.append(task)
    results = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
    deleted_count = sum(1 for res in results if res is True)

    chan_res = await delete_post_from_all_channels(
        post_num,
        bots=GLOBAL_BOTS,
        delete_db_copies=True,
        fallback_bot=message.bot,
    )
    chan_deleted = int(chan_res.get("deleted", 0))

    try:
        from common.db_pool import db_transaction
        db = await get_pool()
        async with db_transaction(db):
            await db.execute(
                "DELETE FROM PostCopies WHERE post_num = ? AND recipient_id != ?",
                (post_num, author_id),
            )
            await db.execute("UPDATE Posts SET is_shadow = 1 WHERE post_num = ?", (post_num,))
    except Exception as db_err:
        logger.warning(f"DB update error in admin_manager.cmd_sdel for #{post_num}: {db_err}")

    await log_global_event(
        'bot',
        f"👻 SDEL: Админ {message.from_user.id} скрытно удалил пост #{post_num} на /{board_id}/ "
        f"(PM={deleted_count}, каналы={chan_deleted})"
    )
    pm_total = max(0, len(all_copies) - 1)
    if lang == 'en':
        report = (
            f"👻 Post #{post_num} shadow deleted.\n"
            f"Removed PM copies: {deleted_count} of {pm_total}; archive channels: {chan_deleted}."
        )
    elif lang == 'jp':
        report = (
            f"👻 投稿 #{post_num} をシャドウ削除しました。\n"
            f"削除数: {deleted_count} / {pm_total} (チャンネル: {chan_deleted})."
        )
    else:
        report = (
            f"👻 Пост #{post_num} был 'теневым' образом удален.\n"
            f"Удалено копий: {deleted_count} из {pm_total} (каналы: {chan_deleted})."
        )
    try: await wait_msg.delete()
    except Exception: pass
    await message.answer(report)
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass

@router.message(Command("unban"))
async def cmd_unban(message: types.Message, board_id: str | None, stream: str = 'ru'):
    if not board_id or not is_admin(message.from_user.id, board_id):
        return
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    target_id = None
    if message.reply_to_message:
        target_id = await get_author_id_by_reply(message)

    args = (message.text or message.caption or "").split()
    if len(args) >= 2:
        try:
            target_id = int(args[1])
        except ValueError:
            import traceback; traceback.print_exc()

    if target_id is None:
        if lang == 'en': usage = "Usage: <code>/unban &lt;user_id&gt;</code> or reply to user message."
        elif lang == 'jp': usage = "使用法: <code>/unban &lt;user_id&gt;</code> またはユーザーメッセージに返信します。"
        else: usage = "Использование: <code>/unban &lt;user_id&gt;</code> или ответ на сообщение пользователя."
        await message.answer(usage, parse_mode="HTML")
        try: await message.delete()
        except Exception: pass
        return

    unbanned = False
    async with storage_lock:
        b_data = board_data[board_id]
        if target_id in b_data['users']['banned']:
            b_data['users']['banned'].discard(target_id)
            b_data['users']['active'].add(target_id)
            unbanned = True

    board_name = BOARD_CONFIG[board_id]['name']
    target_anon = f"[{get_anon_id(target_id)}] (ID: <code>{target_id}</code>)"
    if unbanned:
        await add_or_activate_user(target_id, board_id)
        if lang == 'en': msg = f"User {target_anon} unbanned on {board_name}."
        elif lang == 'jp': msg = f"ユーザー {target_anon} のBANを解除しました ({board_name})。"
        else: msg = f"Пользователь {target_anon} разбанен на доске {board_name}."
        await message.answer(msg)
    else:
        if lang == 'en': msg = f"User {target_anon} was not banned."
        elif lang == 'jp': msg = f"ユーザー {target_anon} はBANされていません。"
        else: msg = f"Пользователь {target_anon} не был забанен на этой доске."
        await message.answer(msg)
    try: await message.delete()
    except Exception: pass

@router.message(Command("del"))
async def cmd_del(message: types.Message, board_id: str | None, stream: str = 'ru'):
    if not board_id: return
    user_id = message.from_user.id
    admin_status = is_admin(user_id, board_id)
    is_janitor = False
    janitor_deletes_left = 0
    active_items = {}
    db = None
    if not admin_status:
        import time
        db = await get_pool()
        from common.bot_helpers import _get_user_active_items, sync_janitor_state
        active_items = await _get_user_active_items(db, user_id, board_id)
        janitor_until = active_items.get("janitor_until", 0)
        janitor_deletes_left = active_items.get("janitor_deletes_left", 0)
        if janitor_until > time.time() and janitor_deletes_left > 0:
            is_janitor = True
    if not admin_status and not is_janitor:
        return
    if is_janitor:
        # Same realistic janitor pacing as main /del: 60s cooldown + max 3/day (global).
        _now = time.time()
        _last_del = active_items.get("last_janitor_del_ts", 0) or 0
        if _now - _last_del < 60:
            await message.answer(f"⏳ <b>Метла перегрелась!</b> Подожди {int(60 - (_now - _last_del))} сек перед следующим удалением.", parse_mode="HTML")
            try: await message.delete()
            except Exception: pass
            return
        _hist = [t for t in (active_items.get("janitor_del_history") or []) if _now - t < 86400]
        active_items["janitor_del_history"] = _hist
        if len(_hist) >= 3:
            await message.answer("🚫 <b>Суточный лимит дворника исчерпан!</b> Максимум 3 удаления в сутки.", parse_mode="HTML")
            try: await message.delete()
            except Exception: pass
            return
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if not message.reply_to_message:
        msg = "Reply to a message: <code>/del</code>" if lang == 'en' else               ("返信して使ってください: <code>/del</code>" if lang == 'jp' else                "⚠️ Ответьте на сообщение, которое хотите удалить: <code>/del</code>")
        await message.answer(msg, parse_mode="HTML")
        return
    post_num = None
    async with storage_lock:
        key = (message.chat.id, message.reply_to_message.message_id)
        post_num = message_to_post.get(key)
    if not post_num:
        info = await get_post_info_by_copy(message.chat.id, message.reply_to_message.message_id)
        if info: post_num = info[0]
    if post_num is None:
        err = "Post not found." if lang == 'en' else               ("投稿が見つかりません。" if lang == 'jp' else                "Не нашёл этот пост (возможно, он слишком старый или удалён).")
        await message.answer(err)
        return
    deleted_count = await delete_single_post(post_num, message.bot)
    if is_janitor and deleted_count > 0:
        import json
        if not db:
            db = await get_pool()
        janitor_deletes_left -= 1
        active_items["janitor_deletes_left"] = janitor_deletes_left
        _now = time.time()
        _hist = [t for t in (active_items.get("janitor_del_history") or []) if _now - t < 86400]
        _hist.append(_now)
        active_items["janitor_del_history"] = _hist
        active_items["last_janitor_del_ts"] = _now
        async with db_lock:
            await db.execute(
                "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                (json.dumps(active_items), user_id, board_id)
            )
            await sync_janitor_state(db, user_id, active_items)
            await db.commit()
    role_str = "Админ" if admin_status else "Дворник"
    await log_global_event('bot', f"🗑️ DEL: {role_str} {user_id} удалил пост #{post_num} на /{board_id}/ (и {deleted_count} копий)")
    if is_janitor and deleted_count > 0:
        from shared_state import register_target_attack
        register_target_attack(user_id, duration_seconds=900)
    if lang == 'en':
        resp = f"🗑 Post #{post_num} deleted ({deleted_count} copies)."
        if is_janitor:
            resp += f" 🧹 Janitor Ticket: {janitor_deletes_left} deletes remaining."
    elif lang == 'jp':
        resp = f"🗑 投稿 #{post_num} とコピー ({deleted_count}件) を削除しました。"
        if is_janitor:
            resp += f" 🧹 掃除員チケット: 残り {janitor_deletes_left} 回。"
    else:
        resp = f"🗑 Пост №{post_num} и копии ({deleted_count}) удалены."
        if is_janitor:
            resp += f" 🧹 Удалено как Дворник (по Билету). Осталось: {janitor_deletes_left} удалений."
    await message.answer(resp)
    try: await message.delete()
    except Exception: pass

@router.message(Command("token"))
async def cmd_token(message: types.Message, board_id: str | None, stream: str = 'ru'):
    """
    Генерирует или показывает пользователю его персональный токен для входа на сайт.
    """
    if not board_id: return
    user_id = message.from_user.id
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    try:
        token = await get_or_create_api_token(user_id, generate_unique_token)
        import common.config as _cfg
        site_online = bool(getattr(_cfg, "SITE_ONLINE", False))
        WEBAPP_URL_DISPLAY = "https://tgach.top"
        if lang == 'en':
            offline_note = (
                "\n\n<i>ℹ️ Note: the website is temporarily under maintenance, but your token is saved and ready when it returns.</i>"
                if not site_online else ""
            )
            response_text = (
                "🔑 <b>Your personal token for website access:</b>\n\n"
                f"Use it to log in on {WEBAPP_URL_DISPLAY}. <b>Do not share it with anyone.</b>\n\n"
                f"Tap the token below to copy it:{offline_note}"
            )
        elif lang == 'jp':
            offline_note = (
                "\n\n<i>ℹ️ お知らせ: サイトは現在メンテナンス中ですが、トークンは保存され復旧後に利用できます。</i>"
                if not site_online else ""
            )
            response_text = (
                "🔑 <b>ウェブサイトアクセスのための個人トークン:</b>\n\n"
                f"{WEBAPP_URL_DISPLAY} でログインするために使用します。<b>他人には教えないでください。</b>\n\n"
                f"下のトークンをタップしてコピー:{offline_note}"
            )
        else:
            offline_note = (
                "\n\n<i>ℹ️ Примечание: сайт временно на техобслуживании, но ключ сохранён и сработает сразу после запуска.</i>"
                if not site_online else ""
            )
            response_text = (
                "🔑 <b>Ваш токен для входа на сайт ТГАЧа:</b>\n\n"
                f"Используйте его для входа на {WEBAPP_URL_DISPLAY}.\n<b>Никому его не показывайте.</b>\n\n"
                f"Нажмите на токен ниже, чтобы скопировать его:{offline_note}"
            )
        token_display = f"<code>{token}</code>"
        await message.answer(response_text, parse_mode="HTML")
        await message.answer(token_display, parse_mode="HTML")
    except Exception as e:
        print(f"⛔ Критическая ошибка при генерации токена для user {user_id}: {e}")
        if lang == 'en': error = "An error occurred while creating the token."
        elif lang == 'jp': error = "トークンの作成中にエラーが発生しました。"
        else: error = "Произошла ошибка при создании токена."
        await message.answer(error)
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass

@router.callback_query(F.data.startswith("admin_menu:"))
async def process_admin_menu(callback: types.CallbackQuery, board_id: str | None, stream: str = 'ru'):
    if not board_id or not is_admin(callback.from_user.id, board_id):
        await callback.answer("У вас нет прав.", show_alert=True)
        return

    action = callback.data.split(":")[1]
    b_data = board_data[board_id]

    if action == "lockdown":
        from common.database import set_system_setting
        is_lockdown = b_data.get('lockdown', False)
        # toggle it
        new_val = not is_lockdown
        for _bd in board_data.values():
            if isinstance(_bd, dict):
                _bd['lockdown'] = new_val
        b_data['lockdown'] = new_val
        await set_system_setting('lockdown_enabled', "true" if new_val else "false")

        # update keyboard
        # we can just answer it for now
        status = "ВКЛЮЧЕН" if new_val else "ВЫКЛЮЧЕН"
        await callback.answer(f"Локдаун {status}", show_alert=True)


def _format_archive_cluster_status_text(status_data: dict) -> str:
    pub = status_data.get("public_open")
    stor = status_data.get("private_storage")
    standbys = status_data.get("standby_private") or []
    banned = status_data.get("banned") or []
    rem = status_data.get("remaining_standby_count", len(standbys))
    target_sb = status_data.get("target_standby_count", 2)

    def _fmt(ch: dict | None, empty_lbl: str = "<i>не назначен</i>") -> str:
        if not ch:
            return empty_lbl
        title = escape_html(str(ch.get("title") or ""))
        title_part = f" ({title})" if title else ""
        fails = ch.get("consecutive_failures", 0)
        return f"<code>{ch['channel_id']}</code>{title_part} [fails={fails}]"

    lines = [
        "🗄 <b>Кластер архивных каналов (4-tier)</b>\n",
        f"🌐 <b>public_open (открытый):</b> {_fmt(pub)}",
        f"🔒 <b>private_storage (CDN/сайт):</b> {_fmt(stor)}",
        f"🛡 <b>standby_private (запасные {rem}/{target_sb}):</b>",
    ]
    if standbys:
        for idx, sb in enumerate(standbys, 1):
            lines.append(f"  {idx}. {_fmt(sb)}")
    else:
        lines.append("  <i>нет активных резервов</i>")

    if banned:
        lines.append(f"\n☠️ <b>banned ({len(banned)}):</b>")
        for bch in banned[:10]:
            err = escape_html(str(bch.get("last_error") or "")[:60])
            lines.append(f"  • <code>{bch['channel_id']}</code> ({bch['role']}) {err}".rstrip())

    lines.append(
        "\n<b>Команды:</b>\n"
        "<code>/archive add &lt;id&gt; &lt;public_open|private_storage|standby_private&gt; [title]</code>\n"
        "<code>/archive promote [id]</code> — вывести standby в public_open\n"
        "<code>/archive ban &lt;id&gt;</code> — пометить канал забаненным\n"
        "<code>/archive remove &lt;id&gt;</code> — удалить из реестра\n"
        "<code>/archive wipe_post &lt;post_num&gt;</code> — снести пост из всех каналов и БД"
    )
    return "\n".join(lines)


def _build_archive_status_keyboard(status_data: dict, board_id: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🔄 Обновить статус", callback_data=f"admin_archive:refresh:{board_id}")]
    ]
    if status_data.get("standby_private"):
        rows.append([
            InlineKeyboardButton(
                text="🔁 Вывести standby → public_open",
                callback_data=f"admin_archive:promote:{board_id}",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@archive_admin_router.message(Command("archive"))
async def cmd_archive_manage(message: types.Message, board_id: str | None, stream: str = 'ru'):
    from common.config import ADMIN_IDS, ARCHIVE_CHANNEL_ROLES
    from archive_manager import (
        add_archive_channel_and_sync,
        delete_post_from_all_channels,
        get_archive_cluster_status,
        handle_archive_channel_all_bots_failed,
        promote_archive_channel_and_sync,
        sync_runtime_archive_targets,
    )
    from common.database import remove_archive_channel

    uid = message.from_user.id
    if not ((board_id and is_admin(uid, board_id)) or uid in ADMIN_IDS):
        return

    args = (message.text or message.caption or "").split()
    sub = args[1].lower() if len(args) > 1 else "status"

    if sub in ("status", "list", "info"):
        st = await get_archive_cluster_status()
        kb = _build_archive_status_keyboard(st, board_id or "b")
        await message.answer(_format_archive_cluster_status_text(st), parse_mode="HTML", reply_markup=kb)
        return

    if sub == "add":
        if len(args) < 4:
            await message.answer(
                "Использование: <code>/archive add &lt;channel_id&gt; &lt;public_open|private_storage|standby_private&gt; [title]</code>",
                parse_mode="HTML",
            )
            return
        try:
            cid = int(args[2])
        except ValueError:
            await message.answer("❌ Неверный channel_id.")
            return
        role = args[3].strip().lower()
        if role not in ARCHIVE_CHANNEL_ROLES:
            await message.answer(f"❌ Неизвестная роль. Допустимые: {', '.join(ARCHIVE_CHANNEL_ROLES)}")
            return
        title = " ".join(args[4:]).strip() if len(args) > 4 else ""
        await add_archive_channel_and_sync(cid, role, title=title, demote_existing_single_role=True)
        await log_global_event("bot", f"🗄 ARCHIVE ADD: Admin {uid} added {cid} as {role}")
        st = await get_archive_cluster_status()
        await message.answer(
            f"✅ Канал <code>{cid}</code> добавлен как <b>{role}</b>.\n\n{_format_archive_cluster_status_text(st)}",
            parse_mode="HTML",
        )
        return

    if sub == "promote":
        target_cid = None
        if len(args) >= 3:
            try:
                target_cid = int(args[2])
            except ValueError:
                await message.answer("❌ Неверный channel_id.")
                return
        res = await promote_archive_channel_and_sync(
            target_channel_id=target_cid,
            reason=f"Manual promote by admin {uid}",
            bots=GLOBAL_BOTS,
            notify_admins=False,
        )
        if not res.get("promoted"):
            await message.answer("⚠️ Нет доступного активного standby_private канала для вывода в public_open.")
            return
        await log_global_event(
            "bot",
            f"🔁 ARCHIVE PROMOTE: Admin {uid} promoted {res.get('new_public_channel_id')} "
            f"(old={res.get('old_public_channel_id')})",
        )
        st = await get_archive_cluster_status()
        await message.answer(
            f"✅ Канал <code>{res.get('new_public_channel_id')}</code> выведен в <b>public_open</b>.\n\n"
            f"{_format_archive_cluster_status_text(st)}",
            parse_mode="HTML",
        )
        return

    if sub == "ban":
        if len(args) < 3:
            await message.answer("Использование: <code>/archive ban &lt;channel_id&gt;</code>", parse_mode="HTML")
            return
        try:
            cid = int(args[2])
        except ValueError:
            await message.answer("❌ Неверный channel_id.")
            return
        res = await handle_archive_channel_all_bots_failed(
            cid,
            f"Manually banned by admin {uid}",
            bots=GLOBAL_BOTS,
            all_bots_inaccessible=True,
        )
        st = await get_archive_cluster_status()
        failover_note = ""
        if (res.get("failover") or {}).get("promoted"):
            failover_note = f"\n🔁 Авто-фейловер: выведен <code>{res['failover']['new_public_channel_id']}</code>."
        await message.answer(
            f"☠️ Канал <code>{cid}</code> помечен как <b>banned</b>.{failover_note}\n\n"
            f"{_format_archive_cluster_status_text(st)}",
            parse_mode="HTML",
        )
        return

    if sub in ("remove", "rm", "del"):
        if len(args) < 3:
            await message.answer("Использование: <code>/archive remove &lt;channel_id&gt;</code>", parse_mode="HTML")
            return
        try:
            cid = int(args[2])
        except ValueError:
            await message.answer("❌ Неверный channel_id.")
            return
        removed = await remove_archive_channel(cid)
        await sync_runtime_archive_targets()
        await message.answer(
            f"🗑 Канал <code>{cid}</code> {'удалён из реестра' if removed else 'не найден'}.",
            parse_mode="HTML",
        )
        return

    if sub in ("wipe_post", "wipe"):
        target_pnum = None
        if len(args) >= 3 and args[2].lstrip("#").isascii() and args[2].lstrip("#").isdecimal():
            target_pnum = int(args[2].lstrip("#"))
        elif message.reply_to_message:
            info = await get_post_info_by_copy(message.chat.id, message.reply_to_message.message_id)
            if info:
                target_pnum = info[0]
        if not target_pnum:
            await message.answer("Использование: <code>/archive wipe_post &lt;post_num&gt;</code>", parse_mode="HTML")
            return
        chan_res = await delete_post_from_all_channels(
            target_pnum,
            bots=GLOBAL_BOTS,
            delete_db_copies=False,
            fallback_bot=message.bot,
        )
        pm_deleted = await delete_single_post(target_pnum, message.bot)
        await log_global_event(
            "bot",
            f"🧹 ARCHIVE WIPE POST: Admin {uid} wiped #{target_pnum} "
            f"(channels_deleted={chan_res.get('deleted')}, total={pm_deleted})",
        )
        await message.answer(
            f"🧹 Пост <code>#{target_pnum}</code> снесён отовсюду.\n"
            f"Каналы: {chan_res.get('deleted', 0)}/{chan_res.get('total_copies', 0)} "
            f"(уже удалено: {chan_res.get('already_gone', 0)}); всего с БД/ЛС: {pm_deleted}.",
            parse_mode="HTML",
        )
        return

    st = await get_archive_cluster_status()
    await message.answer(_format_archive_cluster_status_text(st), parse_mode="HTML")


@archive_admin_router.callback_query(F.data.startswith("admin_archive:"))
async def on_admin_archive_callback(callback: types.CallbackQuery):
    from common.config import ADMIN_IDS
    from archive_manager import get_archive_cluster_status, promote_archive_channel_and_sync

    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "refresh"
    board_id = parts[2] if len(parts) > 2 else "b"
    uid = callback.from_user.id
    if not (is_admin(uid, board_id) or uid in ADMIN_IDS):
        await safe_callback_answer(callback, "Нет прав", show_alert=True)
        return

    if action == "promote":
        res = await promote_archive_channel_and_sync(
            reason=f"Callback promote by admin {uid}",
            bots=GLOBAL_BOTS,
            notify_admins=False,
        )
        note = (
            f"Выведен standby: {res.get('new_public_channel_id')}"
            if res.get("promoted")
            else "Нет активного standby_private канала"
        )
        await safe_callback_answer(callback, note, show_alert=not res.get("promoted"))
    else:
        await safe_callback_answer(callback, "Обновлено")

    st = await get_archive_cluster_status()
    if isinstance(callback.message, types.Message):
        try:
            await callback.message.edit_text(
                _format_archive_cluster_status_text(st),
                parse_mode="HTML",
                reply_markup=_build_archive_status_keyboard(st, board_id),
            )
        except TelegramBadRequest:
            pass


@archive_admin_router.message(Command("userlog"))
async def cmd_userlog(message: types.Message, board_id: str | None = None, stream: str = 'ru'):
    """Admin-only command: /userlog <user_id> [limit 1..50]."""
    from common.config import ADMIN_IDS

    if not message.from_user:
        return
    uid = message.from_user.id
    if not (is_admin(uid, board_id) or uid in ADMIN_IDS):
        return

    args = (message.text or message.caption or "").split()
    usage_text = "Использование: <code>/userlog &lt;user_id&gt; [limit 1..50]</code>"
    if len(args) < 2:
        await message.answer(usage_text, parse_mode="HTML")
        return

    raw_uid = args[1].strip().lstrip("@")
    if not raw_uid or not raw_uid.isascii() or not raw_uid.isdecimal():
        await message.answer(usage_text, parse_mode="HTML")
        return
    target_user_id = int(raw_uid)
    if target_user_id <= 0:
        await message.answer(usage_text, parse_mode="HTML")
        return

    limit = 20
    if len(args) >= 3:
        raw_limit = args[2].strip()
        try:
            parsed_limit = int(raw_limit)
        except ValueError:
            await message.answer(usage_text, parse_mode="HTML")
            return
        limit = max(1, min(parsed_limit, 50))

    from common.user_action_log import (
        format_user_action_report,
        get_user_action_history,
        get_user_action_summary,
    )

    entries = await get_user_action_history(target_user_id, limit=limit)
    summary = await get_user_action_summary(target_user_id)
    report = format_user_action_report(
        target_user_id,
        entries,
        summary,
        max_entries=limit,
        max_chars=3800,
    )
    if len(report) > 4000:
        from common.text_chunker import safe_html_truncate
        report = safe_html_truncate(report, 4000)

    await message.answer(report, parse_mode="HTML")
