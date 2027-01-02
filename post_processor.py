import shared_state
import asyncio
import logging
logger = logging.getLogger(__name__)
import random
import time
import json
from datetime import datetime, timezone
from dataclasses import dataclass
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from common.board_config import BOARD_CONFIG
from common.config import SITE_PUBLIC_BASE_URL
from common.html_utils import escape_html
from common.task_manager import spawn_task
from common.database import update_post_content, create_post, get_stream_active_users, process_mentions_and_notify, add_post_copies

from text_assets import VERIFICATION_SUCCESS_MESSAGES
from shared_state import *
from archive_manager import _forward_post_to_realtime_archive, post_special_num_to_channel
async def send_message_to_users(*args, **kwargs):
    import broadcaster
    return await broadcaster.send_message_to_users(*args, **kwargs)
from media_utils import _download_image_with_proxy, _resize_image_if_needed
from post_helpers import format_header, format_thread_post_header, apply_shadow_autoreplace, check_post_numerals, execute_auto_roast
from thread_texts import thread_messages
from collections import defaultdict
import __main__ as main

UTC = timezone.utc
_BOARD_DISPATCH_LOCKS: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

async def update_user_verification_stats(user_id: int, board_id: str, bot: Bot, stream: str):
    if user_id <= 0: return

    from common.db_pool import get_pool, db_lock, db_transaction
    db = await get_pool()

    # Функция спавнится на КАЖДЫЙ пост, а db_lock сериализует весь доступ к базе
    # в процессе. Поздравление о верификации отправляем уже после выхода из
    # лока, иначе сетевой вызов Telegram останавливал бы работу с БД во всём боте.
    should_notify = False
    try:
        async with asyncio.timeout(3.0):
            async with db_lock:
                try:
                    async with db_transaction(db):
                        await db.execute(
                            """
                            INSERT INTO Users (user_id, board_id, posts_count) 
                            VALUES (?, ?, 1) 
                            ON CONFLICT(user_id, board_id) DO UPDATE SET 
                            posts_count = Users.posts_count + 1
                            """,
                            (user_id, board_id)
                        )

                        async with db.execute(
                            """
                            UPDATE Users 
                            SET is_verified_b = 1 
                            WHERE user_id = ? AND board_id = ? 
                            AND posts_count >= 10 AND is_verified_b = 0
                            """,
                            (user_id, board_id)
                        ) as cursor:
                            should_notify = cursor.rowcount > 0

                except Exception as e:
                    should_notify = False
                    print(f"⚠️ Ошибка верификации для {user_id}: {e}")
    except Exception:
        should_notify = False

    if should_notify:
        lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
        msg_text = VERIFICATION_SUCCESS_MESSAGES.get(lang, VERIFICATION_SUCCESS_MESSAGES['ru'])
        try:
            await bot.send_message(user_id, msg_text, parse_mode="HTML")
        except Exception:
            import traceback; traceback.print_exc()

@dataclass
class NewPostContext:
    bot_instance: Bot
    board_id: str
    user_id: int
    content: dict
    reply_to_post: int | None
    is_shadow_muted: bool
    stream: str = 'ru'
    reply_to_message_id: int | None = None
    chat_type: str = 'private'

class NewPostProcessor:
    def __init__(self, context: NewPostContext):
        self.bot_instance = context.bot_instance
        self.board_id = context.board_id
        self.user_id = context.user_id
        self.content = context.content.copy()
        self.reply_to_post = context.reply_to_post
        self.is_shadow_muted = context.is_shadow_muted
        self.stream = context.stream
        self.reply_to_message_id = context.reply_to_message_id
        self.chat_type = getattr(context, 'chat_type', 'private') or 'private'

        self.b_data = board_data.get(self.board_id, {})
        self.current_post_num = None
        self.thread_id = None
        self.referenced_thread_id = None
        self.recipients = set()
        self.reply_info_for_author = {self.user_id: self.reply_to_message_id} if (self.reply_to_message_id and self.user_id > 0) else {}
        self.author_content = {}
        self.final_content = {}
        self.image_bytes_to_send = None
        self.author_image_bytes = None
        self.voice_bytes_to_send = None
        self.author_voice_bytes = None
        self.author_results = None
        self._author_send_timed_out = False
        self.fallback_fetchers = self.content.pop('__fallback_fetcher_tasks', [])

    async def _determine_recipients_and_thread(self):
        user_location = self.b_data.get('user_state', {}).get(self.user_id, {}).get('location', 'main')
        chat_type = getattr(self, 'chat_type', 'private') or 'private'
        if chat_type == 'private' and self.board_id in THREAD_BOARDS and user_location != 'main':
            self.thread_id = user_location
        else:
            self.thread_id = None

        self.referenced_thread_id = None
        if self.reply_to_post:
            async with storage_lock:
                parent_data = messages_storage.get(self.reply_to_post)
            if parent_data:
                t_val = parent_data.get('thread_id') or parent_data.get('referenced_thread_id') or parent_data.get('content', {}).get('thread_id')
                if t_val:
                    self.referenced_thread_id = str(t_val)
            if not self.referenced_thread_id:
                from common.database import get_thread_op_by_post_num
                t_op = await get_thread_op_by_post_num(self.reply_to_post)
                if t_op:
                    self.referenced_thread_id = str(t_op)

        if self.board_id in THREAD_BOARDS and self.thread_id:
            thread_info = self.b_data.get('threads_data', {}).get(self.thread_id)
            if not thread_info:
                from common.thread_manager import get_thread_info
                thread_info = get_thread_info(self.board_id, str(self.thread_id))
            if not thread_info or thread_info.get('is_archived'):
                if user_location != 'main':
                    self.b_data.setdefault('user_state', {}).setdefault(self.user_id, {})['location'] = 'main'
                lang = 'en' if self.board_id == 'int' else 'ru'
                try:
                    await self.bot_instance.send_message(self.user_id, random.choice(thread_messages[lang]['thread_not_found']))
                except Exception:
                    import traceback; traceback.print_exc()
                return False
            if self.user_id in thread_info.get('local_mutes', {}) and time.time() < thread_info['local_mutes'][self.user_id]:
                logger.warning(f"🚫 [POST DROPPED: THREAD_LOCAL_MUTE] user={self.user_id} thread={self.thread_id} board={self.board_id}")
                return False
            if self.user_id in thread_info.get('local_shadow_mutes', {}) and time.time() < thread_info['local_shadow_mutes'][self.user_id]:
                logger.info(f"👻 [POST GHOSTED: THREAD_LOCAL_SHADOW_MUTE] user={self.user_id} thread={self.thread_id} board={self.board_id}")
                self.is_shadow_muted = True
            self.recipients = set(thread_info.get('subscribers', set())) - {self.user_id}
        else:
            active_set = set(self.b_data.get('users', {}).get('active', set()))
            if self.board_id == 'int' or not ENABLE_MULTILANG:
                self.recipients = active_set - {self.user_id}
            else:
                stream_users = await get_stream_active_users(self.board_id, self.stream)
                active_stream_users = set(stream_users).intersection(active_set)
                self.recipients = active_stream_users - {self.user_id}
        if self.content.get('exclude_recipients'):
            try:
                excl = set(self.content.get('exclude_recipients'))
                self.recipients = self.recipients - excl
            except Exception:
                pass
            if isinstance(self.content.get('exclude_recipients'), (set, frozenset)):
                self.content['exclude_recipients'] = list(self.content['exclude_recipients'])
        return True

    async def _apply_content_transformations(self):
        apply_transform = None
        try:
            import main
            apply_transform = getattr(main, '_apply_mode_transformations', None)
        except Exception:
            pass
        if not apply_transform:
            try:
                import __main__ as main_entry
                apply_transform = getattr(main_entry, '_apply_mode_transformations', None)
            except Exception:
                pass

        is_skip_mode_transform = bool(
            self.user_id <= 0
            or self.content.get('is_system_message')
            or self.content.get('is_game')
            or self.content.get('is_newspaper')
            or self.content.get('is_bot_message')
            or self.content.get('is_collage')
        )
        if apply_transform and not is_skip_mode_transform:
            self.author_content = await apply_transform(self.content, self.board_id)
        else:
            self.author_content = self.content.copy()
        try:
            from bot_helpers import is_admin
        except ImportError:
            from common.bot_helpers import is_admin
        if self.user_id > 0 and not is_admin(self.user_id, self.board_id):
            from common.db_pool import get_pool, db_lock
            import time
            try:
                async with asyncio.timeout(2.0):
                    db = await get_pool()
                    async with db_lock:
                        is_cursed = False
                        is_schizo = False
                        is_shat = False
                        is_vomited = False
                        is_flag_ua = False
                        is_flag_ru = False
                        now_ts = int(time.time())

                        # cursed_until is reserved strictly for laxative /curse debuffs (not regular mutes).
                        async with db.execute("SELECT cursed_until, active_items FROM Users WHERE user_id = ?", (self.user_id,)) as c:
                            async for row in c:
                                if row[0] and now_ts < row[0]:
                                    is_cursed = True
                                if row[1]:
                                    try:
                                        itms = json.loads(row[1])
                                        if itms.get("cursed_until", 0) > now_ts:
                                            is_cursed = True
                                        if itms.get("schizo_pill_until", 0) > now_ts:
                                            is_schizo = True
                                        if itms.get("shit_until", 0) > now_ts:
                                            is_shat = True
                                        if itms.get("vomit_until", 0) > now_ts:
                                            is_vomited = True
                                        if itms.get("flag_ua_until", 0) > now_ts:
                                            is_flag_ua = True
                                        if itms.get("flag_ru_until", 0) > now_ts:
                                            is_flag_ru = True
                                    except Exception:
                                        pass

                        from common.debuff_phrases import get_debuff_footer
                        target_fields = []
                        if 'text' in self.author_content and self.author_content['text']:
                            target_fields.append(('text', 3900))
                        elif 'caption' in self.author_content and self.author_content['caption']:
                            target_fields.append(('caption', 950))

                        # Build ordered list of active debuffs
                        active_footers = []
                        if is_cursed:
                            active_footers.append(get_debuff_footer("curse"))
                        if is_shat:
                            active_footers.append(get_debuff_footer("shit"))
                        if is_vomited:
                            active_footers.append(get_debuff_footer("vomit"))
                        if is_flag_ua:
                            active_footers.append(get_debuff_footer("flag_ua"))
                        elif is_flag_ru:
                            active_footers.append(get_debuff_footer("flag_ru"))

                        for field_name, max_units in target_fields:
                            field_val = self.author_content[field_name]
                            if not isinstance(field_val, str) or not field_val.strip():
                                continue

                            schizo_prefix = "💊 <i>[ШИЗО-ТАБЛЕТКА]</i> " if (is_schizo and "ШИЗО-ТАБЛЕТКА" not in field_val) else ""
                            schizo_suffix = f"\n\n<i>{get_debuff_footer('schizo')}</i>" if (is_schizo and "ШИЗО-ТАБЛЕТКА" not in field_val) else ""

                            consolidated = ""
                            if active_footers:
                                consolidated = "\n".join(f"<i>{tag}</i>" for tag in active_footers[:2])

                            extra_footer = ""
                            if schizo_suffix and consolidated:
                                extra_footer = f"{schizo_suffix}\n{consolidated}"
                            elif schizo_suffix:
                                extra_footer = schizo_suffix
                            elif consolidated:
                                extra_footer = f"\n\n{consolidated}"

                            # Budget author text length so debuff footer is NEVER cut off
                            from common.bot_helpers import get_telegram_utf16_len
                            footer_units = get_telegram_utf16_len(extra_footer) + get_telegram_utf16_len(schizo_prefix) + 10
                            body_budget = max(100, max_units - footer_units)

                            try:
                                from common.text_chunker import safe_html_truncate
                                from common.text_utils import balance_html_tags
                                if get_telegram_utf16_len(field_val) > body_budget:
                                    truncated = safe_html_truncate(field_val, max_units=body_budget)
                                    field_val = balance_html_tags(truncated)
                            except Exception as trunc_err:
                                logger.warning("Truncation/balance failed in post_processor for post #%s: %s", self.current_post_num, trunc_err)

                            self.author_content[field_name] = f"{schizo_prefix}{field_val}{extra_footer}" 
            except asyncio.TimeoutError:
                logger.warning("Timed out loading active_items/cursed_until for user=%s post #%s", self.user_id, self.current_post_num)
            except Exception as tr_err:
                logger.error("Failed applying content transformations for user=%s post #%s: %s", self.user_id, self.current_post_num, tr_err, exc_info=True)

        try:
            from common.latex_utils import normalize_latex
            for field in ('text', 'caption'):
                val = self.author_content.get(field)
                if val and isinstance(val, str):
                    self.author_content[field] = normalize_latex(val)
        except Exception:
            pass

        is_skip_forward_quote = bool(
            self.user_id <= 0
            or self.content.get('is_system_message')
            or self.content.get('is_bot_message')
        )
        if not is_skip_forward_quote:
            try:
                from common.forward_utils import contains_board_post_header, format_forwarded_quote
                for field in ('text', 'caption'):
                    val = self.author_content.get(field)
                    if val and isinstance(val, str) and contains_board_post_header(val) and '<blockquote' not in val.lower():
                        self.author_content[field] = format_forwarded_quote(val)
            except Exception:
                pass

        self.final_content = apply_shadow_autoreplace(self.author_content)
        # Keep separate media list/item dicts so author-send mutations (e.g. prune_round
        # before a timeout) cannot corrupt final_content queued for DeliveryQueue.
        if self.final_content is self.author_content:
            self.final_content = self.author_content.copy()
        if isinstance(self.final_content.get('media'), list):
            self.final_content['media'] = [
                dict(m) if isinstance(m, dict) else m for m in self.final_content['media']
            ]
        if isinstance(self.author_content.get('media'), list):
            self.author_content['media'] = [
                dict(m) if isinstance(m, dict) else m for m in self.author_content['media']
            ]
        self.final_content['reply_to_post'] = self.reply_to_post
        self.author_content['reply_to_post'] = self.reply_to_post

        self.image_bytes_to_send = self.final_content.pop('image_bytes', None)
        self.author_image_bytes = self.author_content.pop('image_bytes', None)
        self.voice_bytes_to_send = self.final_content.pop('voice_bytes', None)
        self.author_voice_bytes = self.author_content.pop('voice_bytes', None)
        self.final_content.pop('exclude_recipients', None)
        self.author_content.pop('exclude_recipients', None)

    async def _create_post_record(self, now_dt):
        self.final_content.pop('exclude_recipients', None)
        self.current_post_num = await create_post(
            board_id=self.board_id,
            author_id=self.user_id,
            content=self.final_content,
            timestamp=now_dt.timestamp(),
            reply_to=self.reply_to_post,
            is_shadow_muted=self.is_shadow_muted,
            is_from_site=False,
            thread_id_from_bot=self.thread_id,
            stream=self.stream
        )

        # Fallback retry if create_post returned None (e.g. temporary SQLite lock/timeout)
        if self.current_post_num is None:
            max_retries = 4
            delays = [0.3, 0.8, 1.5, 3.0]
            for attempt in range(max_retries):
                base_delay = delays[attempt] if attempt < len(delays) else 2.5
                retry_delay = base_delay + random.uniform(0.05, 0.15)
                logger.warning(
                    f"⚠️ [POST_RECORD_RETRY] create_post returned None for user={self.user_id} board={self.board_id}. "
                    f"Retrying ({attempt + 1}/{max_retries}) after {retry_delay:.2f}s..."
                )
                await asyncio.sleep(retry_delay)
                self.current_post_num = await create_post(
                    board_id=self.board_id,
                    author_id=self.user_id,
                    content=self.final_content,
                    timestamp=now_dt.timestamp(),
                    reply_to=self.reply_to_post,
                    is_shadow_muted=self.is_shadow_muted,
                    is_from_site=False,
                    thread_id_from_bot=self.thread_id,
                    stream=self.stream
                )
                if self.current_post_num is not None:
                    logger.info(
                        f"✅ [POST_RECORD_RESCUED] Post #{self.current_post_num} successfully created on retry {attempt + 1} "
                        f"for user={self.user_id} board={self.board_id}"
                    )
                    break

        if self.current_post_num is not None and self.user_id > 0:
            spawn_task(update_user_verification_stats(self.user_id, self.board_id, self.bot_instance, self.stream))
            try:
                from daily_abu_airdrop_engine import check_and_grant_newbie_post_bonus
                spawn_task(check_and_grant_newbie_post_bonus(self.user_id, self.board_id, self.bot_instance))
            except Exception:
                pass
            try:
                from common.referral_engine import activate_pending_referral
                from common.db_pool import get_pool as _get_ref_pool

                async def _maybe_activate_ref(_uid: int = self.user_id, _bid: str = self.board_id, _bot=self.bot_instance, _stream: str = self.stream):
                    _db = await _get_ref_pool()
                    await activate_pending_referral(_db, _bot, _uid, board_id=_bid, stream=_stream)

                spawn_task(_maybe_activate_ref(), name=f"ref_activate_{self.user_id}")
            except Exception:
                pass

        if self.current_post_num is None:
            logger.error(
                f"❌ [POST_RECORD_FAILED: DB_EXHAUSTED] Could not create post for user={self.user_id} "
                f"board={self.board_id} reply_to={self.reply_to_post}"
            )
            if self.user_id > 0:
                try:
                    lang = 'en' if self.board_id == 'int' else 'ru'
                    error_text = None
                    if self.reply_to_post:
                        # Check if parent post actually exists before claiming it was deleted
                        from common.database import get_post_by_num
                        parent_post = await get_post_by_num(self.reply_to_post)
                        if not parent_post:
                            error_text = (
                                "Error: The post you are replying to has been deleted."
                                if lang == 'en'
                                else "Ошибка: пост, на который вы отвечаете, был удален."
                            )
                    if not error_text:
                        error_text = (
                            "⚠️ Database is temporarily busy. Please re-send your message in a few seconds."
                            if lang == 'en'
                            else "⚠️ Сервер временно перегружен, база данных занята. Пожалуйста, отправьте сообщение повторно через пару секунд."
                        )
                    await self.bot_instance.send_message(self.user_id, error_text)
                except (TelegramForbiddenError, TelegramBadRequest):
                    pass
                except Exception as ex:
                    logger.warning(f"Failed to send failure notification to user {self.user_id}: {ex}")
            return False

        if not self.is_shadow_muted:
            mark_weekly_active_delivery_user(self.board_id, self.user_id)
        locally_created_posts.append(self.current_post_num)
        self.final_content['post_num'] = self.current_post_num
        self.author_content['post_num'] = self.current_post_num
        async with storage_lock:
            state['post_counter'] = max(state.get('post_counter', 0), self.current_post_num)
            messages_storage[self.current_post_num] = {
                'author_id': self.user_id, 'timestamp': now_dt,
                'content': self.final_content.copy(),
                'author_message_id': None, 'board_id': self.board_id, 'thread_id': self.thread_id,
                'chain_depth': 0
            }
        return True

    def _is_system_post(self) -> bool:
        is_web_post = bool(
            self.content.get('is_from_site')
            or self.content.get('from_site')
            or self.content.get('is_web')
        )
        return bool(
            self.content.get('is_system_message')
            or self.content.get('is_bot_message')
            or self.content.get('is_cyberchad')
            or self.content.get('is_ai_roast')
            or self.content.get('is_ai')
            or self.content.get('is_anchor')
            or self.user_id < 0
            or (self.user_id == 0 and not is_web_post)
        )

    async def _format_and_update_headers(self):
        try:
            is_system_post = self._is_system_post()
            if self.thread_id:
                thread_info = self.b_data.get('threads_data', {}).get(self.thread_id)
                local_post_num = len(thread_info.get('posts', [])) + 1
                header_text = await format_thread_post_header(self.board_id, local_post_num, self.user_id, thread_info, stream=self.stream, global_post_num=self.current_post_num)
            else:
                header_text = await format_header(self.board_id, self.current_post_num, author_id=self.user_id, stream=self.stream, is_system=is_system_post)
            # Метка баяна идёт первой строкой заголовка. Заголовок и так собирается
            # здесь перед отправкой, поэтому это конкатенация строки — ни одного
            # лишнего запроса к Telegram (реакцией это стоило бы по вызову API
            # на КАЖДОГО получателя).
            repost_count = self.content.get('repost_count')
            if isinstance(repost_count, int) and repost_count > 1:
                header_text = f"🪗 БАЯН ×{repost_count}\n{header_text}"
            self.final_content['header'] = header_text
            self.author_content['header'] = header_text
            self.final_content.pop('exclude_recipients', None)
            self.author_content.pop('exclude_recipients', None)

            if self.referenced_thread_id and not self.thread_id:
                from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                thread_info = self.b_data.get('threads_data', {}).get(self.referenced_thread_id)
                t_title = thread_info.get('title') if thread_info else None
                if not t_title:
                    from common.thread_manager import get_thread_info
                    ti = get_thread_info(self.board_id, str(self.referenced_thread_id))
                    t_title = ti.get('title') if ti else f"Тред #{self.referenced_thread_id}"
                safe_title = escape_html(t_title or f"Тред #{self.referenced_thread_id}")
                site_url = f"{SITE_PUBLIC_BASE_URL}/{self.board_id}/res/{self.referenced_thread_id}.html#{self.current_post_num}"

                thread_link_line = f"\n\n🧵 <a href=\"{site_url}\">[Тред: {safe_title}]</a>"
                # Keep final_content clean for web/database persistence.
                # Only append thread_link_line to author_content for Telegram private notifications.
                if self.author_content.get('text'):
                    self.author_content['text'] = self.author_content['text'] + thread_link_line
                elif self.author_content.get('caption') is not None:
                    self.author_content['caption'] = (self.author_content.get('caption') or '') + thread_link_line
                else:
                    self.author_content['caption'] = f"🧵 <a href=\"{site_url}\">[Тред: {safe_title}]</a>"

                board_btn_text = "Open on Website 🌐" if self.stream == 'en' else ("サイトで開く 🌐" if self.stream == 'jp' else "🌐 Открыть тред на сайте")
                self.board_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=board_btn_text, url=site_url)]
                ])

            db_content_to_save = dict(self.final_content)
            db_content_to_save.pop('image_bytes', None)
            db_content_to_save.pop('preview_bytes', None)
            db_content_to_save.pop('voice_bytes', None)
            await update_post_content(self.current_post_num, db_content_to_save)
        finally:
            if self.image_bytes_to_send:
                self.final_content['image_bytes'] = self.image_bytes_to_send
            if self.author_image_bytes:
                self.author_content['image_bytes'] = self.author_image_bytes
            if self.voice_bytes_to_send:
                self.final_content['voice_bytes'] = self.voice_bytes_to_send
            if self.author_voice_bytes:
                self.author_content['voice_bytes'] = self.author_voice_bytes

    async def _execute_fallback_rescue(self, e):
        print(f"ℹ️ Ошибка отправки поста #{self.current_post_num} по URL. Запускаю 'Спасательный Цикл'...")
        loop = asyncio.get_running_loop()
        fallback_succeeded = False
        initial_url = self.final_content.get('image_url')
        async def initial_fetcher(): return initial_url
        all_fetchers = [initial_fetcher] + self.fallback_fetchers
        random.shuffle(all_fetchers)
        for i, fetcher in enumerate(all_fetchers):
            print(f"  -> Попытка спасения #{i + 1}/{len(all_fetchers)}...")
            try:
                url_to_try = await fetcher()
                if not url_to_try:
                    print("    -> Получен пустой URL, пропускаю.")
                    continue
                download_result = await _download_image_with_proxy(url_to_try)
                if not download_result:
                    print("    -> Скачивание не удалось.")
                    continue
                processed_bytes = await loop.run_in_executor(None, _resize_image_if_needed, download_result[0])
                fallback_content = self.author_content.copy()
                fallback_content.pop('image_url', None)
                fallback_content['image_bytes'] = processed_bytes
                self.author_results = await send_message_to_users(shared_state.BroadcastConfig(
                    bot_instance=self.bot_instance, board_id=self.board_id, recipients={self.user_id},
                    content=fallback_content, reply_info=self.reply_info_for_author
                ))
                if self.author_results:
                    self.final_content.pop('image_url', None)
                    self.final_content['image_bytes'] = processed_bytes
                    fallback_succeeded = True
                    print(f"✅ 'Спасательный Цикл' для поста #{self.current_post_num} успешен.")
                    break
                else:
                    print("    -> Отправка байтов также не удалась. Пробую следующий источник.")
            except TelegramRetryAfter as tra:
                wait_t = float(getattr(tra, "retry_after", 1) or 1)
                await asyncio.sleep(min(wait_t + 0.2, 4.0))
                try:
                    self.author_results = await send_message_to_users(shared_state.BroadcastConfig(
                        bot_instance=self.bot_instance, board_id=self.board_id, recipients={self.user_id},
                        content=fallback_content, reply_info=self.reply_info_for_author
                    ))
                    if self.author_results:
                        self.final_content.pop('image_url', None)
                        self.final_content['image_bytes'] = processed_bytes
                        fallback_succeeded = True
                        print(f"✅ 'Спасательный Цикл' для поста #{self.current_post_num} успешен после TelegramRetryAfter.")
                        break
                except Exception:
                    pass
            except Exception as ex:
                print(f"    -> Ошибка в цикле спасения: {type(ex).__name__}: {ex}")
                continue
        if not fallback_succeeded:
            print(f"⚠️ 'Спасательный цикл' не помог для поста #{self.current_post_num}. Ошибка: {e}. Пост будет обработан без message_id автора.")

    async def _send_to_author_with_fallback(self):
        if self.user_id <= 0:
            return
        try:
            async with asyncio.timeout(15.0):
                self.author_results = await send_message_to_users(shared_state.BroadcastConfig(
                    bot_instance=self.bot_instance,
                    board_id=self.board_id,
                    recipients={self.user_id},
                    content=self.author_content,
                    reply_info=self.reply_info_for_author,
                    keyboard=getattr(self, 'board_keyboard', None),
                    verbose=False
                ))
        except TelegramRetryAfter as e:
            retry_delay = float(getattr(e, "retry_after", 1) or 1)
            if retry_delay <= 4.0:
                await asyncio.sleep(retry_delay + 0.2)
                try:
                    async with asyncio.timeout(10.0):
                        self.author_results = await send_message_to_users(shared_state.BroadcastConfig(
                            bot_instance=self.bot_instance,
                            board_id=self.board_id,
                            recipients={self.user_id},
                            content=self.author_content,
                            reply_info=self.reply_info_for_author,
                            keyboard=getattr(self, 'board_keyboard', None),
                            verbose=False
                        ))
                except (TimeoutError, asyncio.TimeoutError) as ex:
                    self._author_send_timed_out = True
                    logger.warning(
                        "⚠️ [AUTHOR_SEND_TIMEOUT] Retry after TelegramRetryAfter timed out for post #%s user=%s (ambiguous delivery): %s",
                        self.current_post_num, self.user_id, ex,
                    )
                except Exception as ex:
                    logger.warning(f"Retry after TelegramRetryAfter failed for user {self.user_id}: {ex}")
            else:
                logger.warning(f"TelegramRetryAfter too long ({retry_delay}s) for author {self.user_id}. Falling back to delivery queue.")
        except (TimeoutError, asyncio.TimeoutError) as e:
            self._author_send_timed_out = True
            logger.warning(
                "⚠️ [AUTHOR_SEND_TIMEOUT] Direct send for post #%s to author %s timed out (ambiguous delivery; skipping blind re-enqueue): %s",
                self.current_post_num, self.user_id, e,
            )
        except TelegramBadRequest as e:
            if 'image_url' in self.final_content:
                await self._execute_fallback_rescue(e)
            else:
                print(f"⚠️ Не удалось отправить текстовый пост #{self.current_post_num} автору из-за ошибки: {e}. Пост будет обработан без message_id автора.")
        except Exception as e:
            print(f"⚠️ Не удалось отправить пост #{self.current_post_num} автору из-за сетевой/другой ошибки: {e}. Пост будет обработан без message_id автора.")

    async def _save_to_memory(self, now_dt):
        async with storage_lock:
            state['post_counter'] = max(state.get('post_counter', 0), self.current_post_num)
            effective_tid = self.thread_id or getattr(self, 'referenced_thread_id', None)
            if effective_tid:
                thread_info_safe = self.b_data.get('threads_data', {}).get(effective_tid)
                if not thread_info_safe:
                    from common.thread_manager import get_thread_info
                    thread_info_safe = get_thread_info(self.board_id, str(effective_tid))
                if thread_info_safe and 'posts' in thread_info_safe:
                    if self.current_post_num not in thread_info_safe['posts']:
                        thread_info_safe['posts'].append(self.current_post_num)
                    thread_info_safe['last_activity_at'] = time.time()
            content_for_ram = self.final_content.copy()
            content_for_ram.pop('image_bytes', None)
            content_for_ram.pop('preview_bytes', None)
            content_for_ram.pop('voice_bytes', None)
            if content_for_ram.get('type') == 'media_group' and isinstance(content_for_ram.get('media'), list):
                cleaned_media = []
                for item in content_for_ram['media']:
                    if isinstance(item, dict):
                        m_val = item.get('media')
                        c_item = {
                            'type': item.get('type'),
                            'file_id': item.get('file_id') or getattr(m_val, 'file_id', None) or (m_val if isinstance(m_val, str) else None)
                        }
                        for extra_k in ('file_unique_id', 'thumbnail_file_id', 'thumbnail_file_unique_id', 'filename', 'mime_type'):
                            extra_v = item.get(extra_k)
                            if isinstance(extra_v, str) and extra_v.strip():
                                c_item[extra_k] = extra_v.strip()
                        cleaned_media.append(c_item)
                    else:
                        m_val = getattr(item, 'media', None)
                        c_item = {
                            'type': getattr(item, 'type', None),
                            'file_id': getattr(m_val, 'file_id', None) or (m_val if isinstance(m_val, str) else None)
                        }
                        m_uid = getattr(m_val, 'file_unique_id', None)
                        if isinstance(m_uid, str) and m_uid.strip():
                            c_item['file_unique_id'] = m_uid.strip()
                        cleaned_media.append(c_item)
                content_for_ram['media'] = cleaned_media

            chain_depth = 0
            reply_to = self.final_content.get('reply_to_post')
            if reply_to is None:
                reply_to = getattr(self, 'reply_to_post', None)
            if reply_to:
                content_for_ram.setdefault('reply_to_post', reply_to)
                parent_data = messages_storage.get(reply_to)
                if parent_data:
                    chain_depth = parent_data.get('chain_depth', 0) + 1

            messages_storage[self.current_post_num] = {
                'author_id': self.user_id, 'timestamp': now_dt,
                'content': content_for_ram,
                'author_message_id': None, 'board_id': self.board_id, 'thread_id': self.thread_id,
                'referenced_thread_id': getattr(self, 'referenced_thread_id', None),
                'chain_depth': chain_depth,
                'reply_to_post_num': reply_to,
                'reply_to': reply_to,
            }
            if MAX_MESSAGES_IN_MEMORY > 0:
                _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)
            if MAX_COPY_MAP_POSTS_IN_MEMORY > 0:
                _trim_post_copy_maps_unlocked(MAX_COPY_MAP_POSTS_IN_MEMORY)

            if chain_depth > 0 and chain_depth % 15 == 0:
                try:
                    bot_for_roast = GLOBAL_BOTS.get(self.board_id)
                    stream_to_pass = self.stream if self.stream else 'ru'
                    spawn_task(execute_auto_roast(self.board_id, stream_to_pass, bot_for_roast))
                except Exception as e:
                    print(f"Error triggering auto_roast: {e}")

    async def _process_author_results(self):
        if not (self.author_results and self.author_results[0] and self.author_results[0][1]):
            return
        sent_messages = self.author_results[0][1]
        messages_to_process = sent_messages if isinstance(sent_messages, list) else [sent_messages]
        media_entries_for_db: list[tuple[str, str]] = []
        if self.final_content.get('type') == 'media_group' and messages_to_process:
            orig_media = self.final_content.get('media') if isinstance(self.final_content.get('media'), list) else []
            new_media_items = []
            for idx, msg in enumerate(messages_to_process):
                item = {}
                media_obj = None
                p_attr = getattr(msg, 'photo', None)
                v_attr = getattr(msg, 'video', None)
                d_attr = getattr(msg, 'document', None)
                a_attr = getattr(msg, 'audio', None)
                if p_attr and hasattr(p_attr[-1], 'file_id') and isinstance(p_attr[-1].file_id, str):
                    media_obj = p_attr[-1]
                    item = {'type': 'photo', 'file_id': media_obj.file_id}
                    if len(p_attr) > 1 and isinstance(getattr(p_attr[0], 'file_id', None), str):
                        item['thumbnail_file_id'] = p_attr[0].file_id
                        t_uid = getattr(p_attr[0], 'file_unique_id', None)
                        if isinstance(t_uid, str) and t_uid.strip():
                            item['thumbnail_file_unique_id'] = t_uid.strip()
                elif v_attr and hasattr(v_attr, 'file_id') and isinstance(v_attr.file_id, str):
                    media_obj = v_attr
                    item = {'type': 'video', 'file_id': v_attr.file_id}
                elif d_attr and hasattr(d_attr, 'file_id') and isinstance(d_attr.file_id, str):
                    media_obj = d_attr
                    item = {'type': 'document', 'file_id': d_attr.file_id}
                elif a_attr and hasattr(a_attr, 'file_id') and isinstance(a_attr.file_id, str):
                    media_obj = a_attr
                    item = {'type': 'audio', 'file_id': a_attr.file_id}
                if item and media_obj is not None:
                    orig_item = orig_media[idx] if idx < len(orig_media) and isinstance(orig_media[idx], dict) else {}
                    m_uid = getattr(media_obj, 'file_unique_id', None)
                    if isinstance(m_uid, str) and m_uid.strip():
                        item['file_unique_id'] = m_uid.strip()
                    elif isinstance(orig_item.get('file_unique_id'), str) and orig_item['file_unique_id'].strip():
                        item['file_unique_id'] = orig_item['file_unique_id'].strip()
                    if item['type'] != 'photo':
                        t_obj = getattr(media_obj, 'thumbnail', None) or getattr(media_obj, 'thumb', None)
                        if t_obj:
                            t_fid = getattr(t_obj, 'file_id', None)
                            t_uid = getattr(t_obj, 'file_unique_id', None)
                            if isinstance(t_fid, str) and t_fid.strip() and t_fid.strip() != item['file_id']:
                                item['thumbnail_file_id'] = t_fid.strip()
                            if isinstance(t_uid, str) and t_uid.strip() and t_uid.strip() != item.get('file_unique_id'):
                                item['thumbnail_file_unique_id'] = t_uid.strip()
                    for extra_k in ('thumbnail_file_id', 'thumbnail_file_unique_id', 'filename', 'mime_type'):
                        if extra_k not in item and isinstance(orig_item.get(extra_k), str) and orig_item[extra_k].strip():
                            item[extra_k] = orig_item[extra_k].strip()
                if item:
                    new_media_items.append(item)
                    media_entries_for_db.append((item['type'], item['file_id']))
            if new_media_items:
                self.final_content['media'] = new_media_items
                self.final_content.pop('image_url', None)
                self.final_content.pop('image_bytes', None)
                self.final_content.pop('preview_bytes', None)
                self.final_content.pop('voice_bytes', None)
                async with storage_lock:
                    if self.current_post_num in messages_storage:
                        stored_msg = messages_storage[self.current_post_num]
                        if isinstance(stored_msg.get('content'), dict):
                            stored_msg['content']['media'] = new_media_items
        elif messages_to_process:
            msg = messages_to_process[0]
            file_id_to_persist = None
            file_uid_to_persist = None
            thumb_id_to_persist = None
            thumb_uid_to_persist = None
            file_type_to_persist = str(self.final_content.get('type') or '').split('.')[-1].lower()
            p_attr = getattr(msg, 'photo', None)
            v_attr = getattr(msg, 'video', None)
            anim_attr = getattr(msg, 'animation', None)
            voice_attr = getattr(msg, 'voice', None)
            a_attr = getattr(msg, 'audio', None)
            d_attr = getattr(msg, 'document', None)
            is_nsfw_collage_preview = (
                file_type_to_persist == 'document'
                and bool(self.final_content.get('is_collage'))
                and bool(self.final_content.get('is_nsfw'))
                and bool(p_attr)
                and not d_attr
            )
            if is_nsfw_collage_preview and hasattr(p_attr[-1], 'file_id') and isinstance(p_attr[-1].file_id, str):
                # Author with /nsfw on received a spoilered photo preview; preserve document bytes for /nsfw off recipients.
                pfid = p_attr[-1].file_id
                self.final_content['preview_file_id'] = pfid
                author_bot_id = getattr(self.bot_instance, 'id', None)
                if author_bot_id:
                    try:
                        from common.database import register_file_owner
                        spawn_task(register_file_owner(pfid, author_bot_id))
                    except Exception as _own_err:
                        logger.debug("register_file_owner failed for collage preview post #%s: %s", self.current_post_num, _own_err)
                if self.current_post_num:
                    async with storage_lock:
                        p_rec = messages_storage.get(self.current_post_num)
                        if isinstance(p_rec, dict) and isinstance(p_rec.get('content'), dict):
                            p_rec['content']['preview_file_id'] = pfid
            elif file_type_to_persist == 'document' and d_attr and hasattr(d_attr, 'file_id') and isinstance(d_attr.file_id, str):
                file_id_to_persist = d_attr.file_id
                file_uid_to_persist = getattr(d_attr, 'file_unique_id', None)
                file_type_to_persist = 'document'
                t_obj = getattr(d_attr, 'thumbnail', None) or getattr(d_attr, 'thumb', None)
                if t_obj and isinstance(getattr(t_obj, 'file_id', None), str):
                    thumb_id_to_persist = t_obj.file_id
                    thumb_uid_to_persist = getattr(t_obj, 'file_unique_id', None)
            elif p_attr and hasattr(p_attr[-1], 'file_id') and isinstance(p_attr[-1].file_id, str):
                file_id_to_persist = p_attr[-1].file_id
                file_uid_to_persist = getattr(p_attr[-1], 'file_unique_id', None)
                file_type_to_persist = file_type_to_persist or 'photo'
                if len(p_attr) > 1 and hasattr(p_attr[0], 'file_id') and isinstance(p_attr[0].file_id, str):
                    thumb_id_to_persist = p_attr[0].file_id
                    thumb_uid_to_persist = getattr(p_attr[0], 'file_unique_id', None)
            elif v_attr and hasattr(v_attr, 'file_id') and isinstance(v_attr.file_id, str):
                file_id_to_persist = v_attr.file_id
                file_uid_to_persist = getattr(v_attr, 'file_unique_id', None)
                file_type_to_persist = file_type_to_persist or 'video'
                t_obj = getattr(v_attr, 'thumbnail', None) or getattr(v_attr, 'thumb', None)
                if t_obj and isinstance(getattr(t_obj, 'file_id', None), str):
                    thumb_id_to_persist = t_obj.file_id
                    thumb_uid_to_persist = getattr(t_obj, 'file_unique_id', None)
            elif anim_attr and hasattr(anim_attr, 'file_id') and isinstance(anim_attr.file_id, str):
                file_id_to_persist = anim_attr.file_id
                file_uid_to_persist = getattr(anim_attr, 'file_unique_id', None)
                file_type_to_persist = file_type_to_persist or 'animation'
                t_obj = getattr(anim_attr, 'thumbnail', None) or getattr(anim_attr, 'thumb', None)
                if t_obj and isinstance(getattr(t_obj, 'file_id', None), str):
                    thumb_id_to_persist = t_obj.file_id
                    thumb_uid_to_persist = getattr(t_obj, 'file_unique_id', None)
            elif voice_attr and hasattr(voice_attr, 'file_id') and isinstance(voice_attr.file_id, str):
                file_id_to_persist = voice_attr.file_id
                file_uid_to_persist = getattr(voice_attr, 'file_unique_id', None)
                file_type_to_persist = 'voice'
            elif a_attr and hasattr(a_attr, 'file_id') and isinstance(a_attr.file_id, str):
                file_id_to_persist = a_attr.file_id
                file_uid_to_persist = getattr(a_attr, 'file_unique_id', None)
                file_type_to_persist = file_type_to_persist or 'audio'
                t_obj = getattr(a_attr, 'thumbnail', None) or getattr(a_attr, 'thumb', None)
                if t_obj and isinstance(getattr(t_obj, 'file_id', None), str):
                    thumb_id_to_persist = t_obj.file_id
                    thumb_uid_to_persist = getattr(t_obj, 'file_unique_id', None)
            elif d_attr and hasattr(d_attr, 'file_id') and isinstance(d_attr.file_id, str):
                file_id_to_persist = d_attr.file_id
                file_uid_to_persist = getattr(d_attr, 'file_unique_id', None)
                file_type_to_persist = file_type_to_persist or 'document'
                t_obj = getattr(d_attr, 'thumbnail', None) or getattr(d_attr, 'thumb', None)
                if t_obj and isinstance(getattr(t_obj, 'file_id', None), str):
                    thumb_id_to_persist = t_obj.file_id
                    thumb_uid_to_persist = getattr(t_obj, 'file_unique_id', None)
            if file_id_to_persist:
                self.final_content['file_id'] = file_id_to_persist
                if isinstance(file_uid_to_persist, str) and file_uid_to_persist.strip() and not self.final_content.get('file_unique_id'):
                    self.final_content['file_unique_id'] = file_uid_to_persist.strip()
                if thumb_id_to_persist and not self.final_content.get('thumbnail_file_id'):
                    self.final_content['thumbnail_file_id'] = thumb_id_to_persist
                if isinstance(thumb_uid_to_persist, str) and thumb_uid_to_persist.strip() and not self.final_content.get('thumbnail_file_unique_id'):
                    self.final_content['thumbnail_file_unique_id'] = thumb_uid_to_persist.strip()
                self.final_content.pop('image_url', None)
                self.final_content.pop('image_bytes', None)
                self.final_content.pop('preview_bytes', None)
                self.final_content.pop('voice_bytes', None)
                self.final_content.pop('file_path', None)
                media_entries_for_db.append((file_type_to_persist or 'photo', file_id_to_persist, thumb_id_to_persist))
        db_content_to_save = dict(self.final_content)
        db_content_to_save.pop('image_bytes', None)
        db_content_to_save.pop('preview_bytes', None)
        db_content_to_save.pop('voice_bytes', None)
        await update_post_content(self.current_post_num, db_content_to_save)
        if self.current_post_num and media_entries_for_db:
            try:
                import hashlib
                from common.db_pool import get_pool, db_lock, db_transaction
                now_ts = time.time()
                async with db_lock:
                    db = await get_pool()
                    async with db_transaction(db):
                        for entry in media_entries_for_db:
                            m_type = entry[0]
                            m_fid = entry[1]
                            m_thumb = entry[2] if len(entry) > 2 else None
                            if not (isinstance(m_fid, str) and m_fid.strip() and not m_fid.strip().startswith('<')):
                                continue
                            sha_temp = hashlib.sha256(m_fid.encode('utf-8')).hexdigest()
                            await db.execute(
                                "INSERT OR IGNORE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, created_at) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (sha_temp, m_fid, m_thumb, m_type, now_ts),
                            )
                            async with db.execute(
                                "SELECT thumbnail_file_id FROM PostFiles WHERE post_num = ? AND original_file_id = ? LIMIT 1",
                                (self.current_post_num, m_fid),
                            ) as cur_pf:
                                pf_row = await cur_pf.fetchone()
                                if pf_row is None:
                                    await db.execute(
                                        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url) "
                                        "VALUES (?, ?, ?, ?, ?, ?)",
                                        (self.current_post_num, m_type, m_fid, m_thumb, None, None),
                                    )
                                elif m_thumb and not pf_row[0]:
                                    await db.execute(
                                        "UPDATE PostFiles SET thumbnail_file_id = COALESCE(thumbnail_file_id, ?) "
                                        "WHERE post_num = ? AND original_file_id = ?",
                                        (m_thumb, self.current_post_num, m_fid),
                                    )
            except Exception as pf_err:
                logger.warning("Failed to persist PostFiles for post #%s: %s", self.current_post_num, pf_err)
        author_message_ids_to_archive = [
            m.message_id if hasattr(m, 'message_id') else int(m)
            for m in messages_to_process if m is not None
        ]
        messages_to_save = messages_to_process
        if author_message_ids_to_archive and self.user_id > 0:
            spawn_task(add_post_copies(self.current_post_num, [(self.user_id, mid) for mid in author_message_ids_to_archive]))
        async with storage_lock:
            stored = messages_storage.get(self.current_post_num)
            if stored is not None:
                stored['author_message_id'] = author_message_ids_to_archive
                clean_content = self.final_content.copy()
                clean_content.pop('image_bytes', None)
                clean_content.pop('preview_bytes', None)
                clean_content.pop('voice_bytes', None)
                stored['content'] = clean_content
            post_to_messages.setdefault(self.current_post_num, {})[self.user_id] = (
                author_message_ids_to_archive[0] if len(author_message_ids_to_archive) == 1 else author_message_ids_to_archive
            )
            for m in messages_to_save:
                mid = m.message_id if hasattr(m, 'message_id') else int(m)
                message_to_post[(self.user_id, mid)] = self.current_post_num

    async def _enqueue_and_notify(self):
        p_num = self.current_post_num
        c_type = self.final_content.get('type', 'text')
        t_info = f" (тред: #{self.thread_id})" if self.thread_id else ""

        author_delivered = bool(self.author_results and self.author_results[0] and self.author_results[0][1])
        author_stats = getattr(self.author_results, 'stats', None)
        author_timed_out = bool(getattr(self, '_author_send_timed_out', False)) or bool(
            isinstance(author_stats, dict) and author_stats.get('timeouts', 0) > 0
        )
        if not author_delivered and self.user_id > 0 and not self.is_shadow_muted:
            if author_timed_out:
                logger.warning(
                    "⚠️ [AUTHOR_DELIVERY_SKIP_TIMEOUT_DUP] Пост #%s для автора %s завершился таймаутом (доставка неоднозначна); пропускаем слепое повторное добавление в очередь.",
                    p_num, self.user_id,
                )
            else:
                self.recipients.add(self.user_id)
                try:
                    print(f"⚠️ [AUTHOR_DELIVERY_FALLBACK] Пост #{p_num} не был подтверждён автору {self.user_id} напрямую. Автор включён в очередь рассылки.")
                except Exception:
                    pass

        recip_count = len(self.recipients) if self.recipients else 0
        try:
            print(f"📥 Пост #{p_num} [/{self.board_id}/]{t_info} получен (тип: {c_type}, получателей: {recip_count})")
        except Exception:
            try:
                print(f"[Received] Post #{p_num} [/{self.board_id}/]{t_info} (type: {c_type}, recipients: {recip_count})")
            except Exception:
                pass

        if not self.is_shadow_muted and self.recipients:
            from delivery_manager import enqueue_board_message
            await enqueue_board_message(self.board_id, {
                'recipients': self.recipients, 'content': self.final_content, 'post_num': self.current_post_num,
                'board_id': self.board_id, 'thread_id': self.thread_id,
                'keyboard': getattr(self, 'board_keyboard', None)
            })

        # If a board user replied to a thread post or notification, deliver also to thread subscribers inside thread
        if not self.is_shadow_muted and getattr(self, 'referenced_thread_id', None) and not self.thread_id:
            thread_info = self.b_data.get('threads_data', {}).get(self.referenced_thread_id)
            if not thread_info:
                from common.thread_manager import get_thread_info
                thread_info = get_thread_info(self.board_id, str(self.referenced_thread_id))
            subs = set(thread_info.get('subscribers', set())) if thread_info else set()
            thread_recipients = (subs - {self.user_id}) - set(self.recipients)
            if thread_recipients:
                from delivery_manager import enqueue_board_message
                await enqueue_board_message(self.board_id, {
                    'recipients': thread_recipients,
                    'content': self.final_content,
                    'post_num': self.current_post_num,
                    'board_id': self.board_id,
                    'thread_id': self.referenced_thread_id,
                    'keyboard': getattr(self, 'board_keyboard', None)
                })

        # Broadcast thread post to active board users without fanfare, with thread hyperlink and web button
        if not self.is_shadow_muted and self.thread_id:
            active_board_users = set(self.b_data.get('users', {}).get('active', set()))
            banned_users = set(self.b_data.get('users', {}).get('banned', set()))
            board_recipients = (active_board_users - self.recipients - {self.user_id}) - banned_users
            if ENABLE_MULTILANG and self.board_id != 'int':
                stream_users = await get_stream_active_users(self.board_id, self.stream)
                board_recipients = board_recipients.intersection(stream_users)

            if board_recipients:
                from delivery_manager import enqueue_board_message
                from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                thread_info = self.b_data.get('threads_data', {}).get(self.thread_id)
                t_title = thread_info.get('title') if thread_info else None
                if not t_title:
                    from common.thread_manager import get_thread_info
                    ti = get_thread_info(self.board_id, str(self.thread_id))
                    t_title = ti.get('title') if ti else f"Тред #{self.thread_id}"
                safe_title = escape_html(t_title or f"Тред #{self.thread_id}")
                site_url = f"{SITE_PUBLIC_BASE_URL}/{self.board_id}/res/{self.thread_id}.html#{self.current_post_num}"

                board_content = dict(self.final_content)
                board_content['header'] = await format_header(self.board_id, self.current_post_num, author_id=self.user_id, stream=self.stream, is_system=self._is_system_post())

                thread_link_line = f"\n\n🧵 <a href=\"{site_url}\">[Тред: {safe_title}]</a>"
                if board_content.get('text'):
                    board_content['text'] = board_content['text'] + thread_link_line
                elif board_content.get('caption') is not None:
                    board_content['caption'] = (board_content.get('caption') or '') + thread_link_line
                else:
                    board_content['caption'] = f"🧵 <a href=\"{site_url}\">[Тред: {safe_title}]</a>"

                board_btn_text = "Open on Website 🌐" if self.stream == 'en' else ("サイトで開く 🌐" if self.stream == 'jp' else "🌐 Открыть тред на сайте")
                board_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=board_btn_text, url=site_url)]
                ])

                await enqueue_board_message(self.board_id, {
                    'recipients': board_recipients,
                    'content': board_content,
                    'post_num': self.current_post_num,
                    'board_id': self.board_id,
                    'thread_id': None,
                    'keyboard': board_keyboard
                })
        should_archive = not self.is_shadow_muted and (self.final_content.get('archive_allowed') or not self.final_content.get('archive_skip'))
        if should_archive:
            spawn_task(_forward_post_to_realtime_archive(
                bot_instance=self.bot_instance, board_id=self.board_id, post_num=self.current_post_num, content=self.final_content, is_shadow_muted=self.is_shadow_muted
            ))
        numeral_level = check_post_numerals(self.current_post_num)
        if numeral_level:
            active_bots = shared_state.GLOBAL_BOTS or getattr(main, 'GLOBAL_BOTS', {}) or {self.board_id: self.bot_instance}
            spawn_task(post_special_num_to_channel(
                bots=active_bots, board_id=self.board_id, post_num=self.current_post_num,
                level=numeral_level, content=self.final_content, author_id=self.user_id
            ))
        if self.thread_id:
            thread_info = self.b_data.get('threads_data', {}).get(self.thread_id)
            if thread_info:
                posts_count = len(thread_info.get('posts', []))
                milestones = [50, 150, 220]
                if posts_count in milestones and posts_count not in thread_info.get('announced_milestones', []):
                    thread_info.setdefault('announced_milestones', []).append(posts_count)
                    active_bots = shared_state.GLOBAL_BOTS or getattr(main, 'GLOBAL_BOTS', {}) or {self.board_id: self.bot_instance}
                    spawn_task(post_thread_notification_to_channel(
                        bots=active_bots, board_id=self.board_id, thread_id=self.thread_id,
                        thread_info=thread_info, event_type='milestone',
                        details={'posts': posts_count}
                    ))
        # Fire reply notifications (UserReplies + NotificationQueue).
        # process_mentions_and_notify handles both >>XXXXX inline quotes and
        # bare Telegram replies (reply_to_post without a quote in the text).
        # ЗАКОММЕНТИРОВАНО: Для бот-бот ответов уведомления со ссылкой на сайт не нужны,
        # так как пользователи находятся в боте и видят ответы в потоке чата.
        # Уведомления в NotificationQueue предназначены для взаимодействия бот-сайт (когда ответ пришел с сайта).
        # _mention_text = self.final_content.get('text', '') or ''
        # _reply_to = self.reply_to_post if self.reply_to_post else None
        # if (not self.is_shadow_muted) and (_mention_text or _reply_to):
        #     spawn_task(process_mentions_and_notify(
        #         source_post_num=self.current_post_num,
        #         board_id=self.board_id,
        #         text=_mention_text,
        #         author_id=self.user_id,
        #         reply_to_ui=_reply_to,
        #     ))
        if self.user_id in self.b_data.get('troll_targets', set()):
            pass

    async def execute(self):
        try:
            if not await self._determine_recipients_and_thread():
                return None

            await self._apply_content_transformations()

            # Per-board dispatch lock guarantees strict monotonic sequence:
            # Post creation -> Header formatting -> Memory store
            # Telegram network dispatch is moved outside the lock to prevent blocking the board.
            board_dispatch_lock = _BOARD_DISPATCH_LOCKS[self.board_id]
            async with board_dispatch_lock:
                now_dt = datetime.now(UTC)
                if not await self._create_post_record(now_dt):
                    return None

                try:
                    await self._format_and_update_headers()
                except Exception as e:
                    print(f"⚠️ Ошибка при форматировании заголовков для поста #{self.current_post_num}: {e}")

                try:
                    await self._save_to_memory(now_dt)
                except Exception as e:
                    print(f"⚠️ Ошибка при сохранении в память поста #{self.current_post_num}: {e}")

            # Network send to author is executed outside the board dispatch lock
            try:
                await self._send_to_author_with_fallback()
                await self._process_author_results()
            except Exception as e:
                print(f"⚠️ Ошибка при отправке подтверждения автору поста #{self.current_post_num}: {e}")

            try:
                await self._enqueue_and_notify()
            except Exception as e:
                print(f"⚠️ Ошибка при добавлении в очередь поста #{self.current_post_num}: {e}")

            return self.current_post_num
        except Exception as e:
            import traceback
            print(f"🔥🔥🔥 ФАТАЛЬНАЯ ОШИБКА в process_new_post для user {self.user_id}: {e}\n{traceback.format_exc()}")
            return self.current_post_num if getattr(self, 'current_post_num', None) else None


def mark_weekly_active_delivery_user(board_id: str, user_id: int):
    if not PRIORITY_DELIVERY_ENABLED or user_id <= 0:
        return
    weekly_active_users.setdefault(board_id, set()).add(user_id)


async def post_thread_notification_to_channel(bots: dict[str, Bot], board_id: str, thread_id: str, thread_info: dict, event_type: str, details: dict | None = None):
    """
    Отправляет унифицированное уведомление о событиях треда в служебный канал.
    :param bots: Словарь с инстансами ботов.
    :param board_id: ID доски.
    :param thread_id: ID треда.
    :param thread_info: Словарь с данными треда.
    :param event_type: Тип события ('new_thread', 'milestone', 'high_activity').
    :param details: Дополнительная информация (например, {'posts': 150} или {'activity': 25.5}).
    """
    if not ARCHIVE_CHANNEL_ID or ARCHIVE_CHANNEL_ID == 0:
        return
    g_bots = getattr(shared_state, 'GLOBAL_BOTS', {}) or {}
    candidate_bots = []
    if bots:
        if bots.get(ARCHIVE_POSTING_BOT_ID):
            candidate_bots.append(bots[ARCHIVE_POSTING_BOT_ID])
        if bots.get('b') and bots['b'] not in candidate_bots:
            candidate_bots.append(bots['b'])
        if bots.get(board_id) and bots[board_id] not in candidate_bots:
            candidate_bots.append(bots[board_id])
        for b in bots.values():
            if b not in candidate_bots:
                candidate_bots.append(b)
    if g_bots:
        if g_bots.get(ARCHIVE_POSTING_BOT_ID) and g_bots[ARCHIVE_POSTING_BOT_ID] not in candidate_bots:
            candidate_bots.append(g_bots[ARCHIVE_POSTING_BOT_ID])
        if g_bots.get('b') and g_bots['b'] not in candidate_bots:
            candidate_bots.append(g_bots['b'])
        for b in g_bots.values():
            if b not in candidate_bots:
                candidate_bots.append(b)

    if not candidate_bots:
        print("⛔ Ошибка: боты для постинга в служебный канал не найдены.")
        return
    details = details or {}
    title = escape_html(thread_info.get('title', 'Без названия'))
    board_name = BOARD_CONFIG.get(board_id, {}).get('name', board_id)
    message_text = ""
    if event_type == 'new_thread':
        message_text = (
            f"<b>🌱 Создан новый тред</b>\n\n"
            f"<b>Доска:</b> {board_name}\n"
            f"<b>Заголовок:</b> {title}"
        )
    elif event_type == 'milestone':
        posts_count = details.get('posts', 0)
        message_text = (
            f"<b>📈 Тред набрал {posts_count} постов</b>\n\n"
            f"<b>Доска:</b> {board_name}\n"
            f"<b>Заголовок:</b> {title}"
        )
    elif event_type == 'high_activity':
        activity = details.get('activity', 0)
        message_text = (
            f"<b>🔥 Высокая активность в треде ({activity:.1f} п/ч)</b>\n\n"
            f"<b>Доска:</b> {board_name}\n"
            f"<b>Заголовок:</b> {title}"
        )
    else:
        return

    from archive_manager import _is_chat_not_found_or_forbidden, _get_bot_key, _BOT_INACCESSIBLE_CHANNELS
    for bot_instance in candidate_bots:
        bot_key = _get_bot_key(bot_instance)
        if (bot_key, ARCHIVE_CHANNEL_ID) in _BOT_INACCESSIBLE_CHANNELS:
            continue
        try:
            await bot_instance.send_message(
                chat_id=ARCHIVE_CHANNEL_ID,
                text=message_text,
                parse_mode="HTML"
            )
            print(f"✅ Уведомление о треде '{title}' (событие: {event_type}) отправлено в канал.")
            return
        except Exception as e:
            if _is_chat_not_found_or_forbidden(e):
                _BOT_INACCESSIBLE_CHANNELS.add((bot_key, ARCHIVE_CHANNEL_ID))
            logger.warning(f"⛔ Не удалось отправить уведомление о треде '{title}' ботом {bot_key}: {e}")

async def process_new_post(params: shared_state.NewPostParams) -> int | None:
    """
    Унифицированная функция для обработки, сохранения и постановки в очередь нового поста.
    Версия 8.0: Гарантирует регистрацию поста в памяти даже при сбое отправки. НИКАКИХ УДАЛЕНИЙ.
    """
    context = NewPostContext(
        bot_instance=params.bot_instance,
        board_id=params.board_id,
        user_id=params.user_id,
        content=params.content,
        reply_to_post=params.reply_to_post,
        is_shadow_muted=params.is_shadow_muted,
        stream=params.stream,
        reply_to_message_id=getattr(params, 'reply_to_message_id', None),
        chat_type=getattr(params, 'chat_type', 'private') or 'private'
    )
    processor = NewPostProcessor(context)
    return await processor.execute()
