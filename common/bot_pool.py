import os
import asyncio
import logging
import itertools
from typing import Optional, Tuple, Dict, List
from pathlib import Path
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from dotenv import load_dotenv
from common.secret_redaction import install_logging_redaction, secret_fingerprint

env_path = Path(__file__).parent.parent / '.env'
load_dotenv(dotenv_path=env_path)

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
install_logging_redaction()
logger = logging.getLogger("BotPool")

class MultiStreamBotPool:
    def __init__(self):
        self.iterators: Dict[str, itertools.cycle] = {}
        self.bots_map: Dict[str, Dict[int, Bot]] = {
            'ru': {}, 'en': {}, 'jp': {}
        }

        # Плоский список для закрытия сессий
        self.all_bots: List[Bot] = []

        # Кэш уникальных ботов, чтобы дубликаты токенов в .env не создавали лишние сессии aiohttp
        self._shared_bots: Dict[int, Bot] = {}

        # Множество загруженных потоков (защита от повторной загрузки)
        self._loaded_streams = set()

        # Множество отключенных/неактивных bot_id (плюс персистентный кэш dead-токенов)
        self.disabled_bot_ids = set()
        self._dead_bots_cache_path = Path(__file__).parent.parent / "data" / "dead_upload_bots.json"
        self._load_dead_bots_cache()

        # Кулдауны ботов по времени (bot_id -> timestamp истечения)
        self.cooldown_bots: Dict[int, float] = {}

        # Обязательно добавляем основной BOT_TOKEN в кэш (это главный опрашиваемый бот для ДМ и кнопок)
        main_token = os.getenv("BOT_TOKEN")
        self._main_bot_id: Optional[int] = None
        if main_token and ':' in main_token:
            try:
                bot_id = int(main_token.split(':')[0])
                _pool_proxy_url = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or os.getenv("PROXY_URL") or None
                bot = Bot(token=main_token, session=AiohttpSession(proxy=_pool_proxy_url))
                self._shared_bots[bot_id] = bot
                self.all_bots.append(bot)
                self._main_bot_id = bot_id
            except Exception as e:
                logger.error("Error loading main BOT_TOKEN into BotPool: %s", e, exc_info=True)

    def _load_dead_bots_cache(self):
        """Загружает кэш недавно умерших (Unauthorized) ботов с TTL 7 дней, чтобы не перебирать их после рестарта."""
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            if not self._dead_bots_cache_path.exists():
                return
            import json, time
            raw = json.loads(self._dead_bots_cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            now = time.time()
            ttl = 7 * 86400
            loaded = 0
            for k, ts in raw.items():
                try:
                    bid = int(k)
                    if isinstance(ts, (int, float)) and (now - ts) < ttl:
                        self.disabled_bot_ids.add(bid)
                        loaded += 1
                except (ValueError, TypeError):
                    continue
            if loaded:
                logger.info(f"🔇 Loaded {loaded} cached dead bot_id(s) from dead_upload_bots.json")
        except Exception as e:
            logger.warning("Failed to load dead bots cache (%s): %s: %s", self._dead_bots_cache_path, type(e).__name__, e)

    def _save_dead_bots_cache(self):
        """Атомарно сохраняет dead bot_id (без секретов/токенов) на диск."""
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            import json, time
            self._dead_bots_cache_path.parent.mkdir(parents=True, exist_ok=True)
            now = time.time()
            existing = {}
            if self._dead_bots_cache_path.exists():
                try:
                    raw = json.loads(self._dead_bots_cache_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        existing = {k: v for k, v in raw.items() if isinstance(v, (int, float)) and (now - v) < 7 * 86400}
                except Exception as read_err:
                    logger.warning("Dead bots cache unreadable/corrupt (%s); rebuilding: %s", self._dead_bots_cache_path, read_err)
                    existing = {}
            for bid in self.disabled_bot_ids:
                existing.setdefault(str(bid), now)
            tmp_p = self._dead_bots_cache_path.with_suffix(".json.tmp")
            tmp_p.write_text(json.dumps(existing, indent=2), encoding="utf-8")
            tmp_p.replace(self._dead_bots_cache_path)
        except Exception as e:
            logger.warning("Failed to save dead bots cache (%s): %s: %s", self._dead_bots_cache_path, type(e).__name__, e)

    def _get_stream_pool(self, stream_code: str) -> str:
        if stream_code == 'en':
            return os.getenv("UPLOAD_BOT_POOL_EN", "")
        if stream_code == 'jp':
            return os.getenv("UPLOAD_BOT_POOL_JP", "")
        return os.getenv("UPLOAD_BOT_POOL_RU", "")

    def init_pool(self, stream: str = 'ru'):
        """Вызывается при старте сервера в main.py для предзагрузки основного пула."""
        self.init_stream(stream)

    def _fallback_stream_to_ru(self, stream_code: str) -> None:
        """Populates a non-'ru' stream with active 'ru' bots even when 'ru' is already loaded."""
        if stream_code == 'ru':
            return
        if 'ru' not in self._loaded_streams:
            self.init_stream('ru')
        ru_active = [
            (bid, bot) for bid, bot in self.bots_map.get('ru', {}).items()
            if bid not in self.disabled_bot_ids
        ]
        if ru_active:
            self.bots_map[stream_code] = dict(ru_active)
            self.iterators[stream_code] = itertools.cycle(ru_active)
            self.iterators.setdefault('ru', itertools.cycle(ru_active))
            logger.info(
                f"🔄 Stream '{stream_code}' has 0 active bots; falling back to {len(ru_active)} active bot(s) from 'ru'."
            )

    def init_stream(self, stream_code: str):
        """Атомарная и ленивая инициализация пула для конкретного региона."""
        if stream_code in self._loaded_streams:
            if stream_code != 'ru' and not self.bots_map.get(stream_code):
                self._fallback_stream_to_ru(stream_code)
            return

        # Сразу ставим флаг, чтобы параллельные загрузки файлов (asyncio.gather)
        # не запустили инициализацию одновременно (Race Condition)
        self._loaded_streams.add(stream_code)

        pool_str = self._get_stream_pool(stream_code)

        # Fallback для старых конфигов
        if stream_code == 'ru' and not pool_str:
            pool_str = os.getenv("UPLOAD_BOT_POOL", "")

        if not pool_str:
            if stream_code != 'ru':
                self._fallback_stream_to_ru(stream_code)
            return

        tokens = [t.strip() for t in pool_str.split(',') if t.strip()]
        bots_list = []

        for t in tokens:
            try:
                if ':' not in t:
                    logger.warning(
                        "⚠️ Skipping malformed bot token '%s' for stream '%s' (missing ':')",
                        secret_fingerprint(t), stream_code,
                    )
                    continue
                bot_id = int(t.split(':')[0])

                # Если бот помечен как мертвый, пропускаем
                if bot_id in self.disabled_bot_ids:
                    continue

                # Если бот уже есть в ЭТОМ пуле
                if bot_id in self.bots_map[stream_code]:
                    continue

                # Если этот токен уже загружен другим потоком (например, EN берет из RU) - переиспользуем!
                if bot_id in self._shared_bots:
                    bot = self._shared_bots[bot_id]
                else:
                    # Создаем новую сессию только для уникальных токенов
                    _pool_proxy_url = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or os.getenv("PROXY_URL") or None
                    bot = Bot(token=t, session=AiohttpSession(proxy=_pool_proxy_url))
                    self._shared_bots[bot_id] = bot
                    self.all_bots.append(bot)

                self.bots_map[stream_code][bot_id] = bot
                bots_list.append((bot_id, bot))

            except Exception as e:
                safe_token = secret_fingerprint(t)
                logger.error(f"❌ Error loading bot token '{safe_token}' for {stream_code}: {e}", exc_info=True)

        if bots_list:
            self.iterators[stream_code] = itertools.cycle(bots_list)
            logger.info(f"✅ Loaded {len(bots_list)} unique bots for stream '{stream_code}'")
        else:
            if stream_code != 'ru':
                self._fallback_stream_to_ru(stream_code)
            if stream_code != 'ru' and self.bots_map.get(stream_code):
                logger.info(
                    f"ℹ️ Stream '{stream_code}' has no dedicated valid tokens; falling back to 'ru'."
                )
            else:
                logger.warning(f"⚠️ No valid bots found for stream '{stream_code}'")

    def mark_bot_cooldown(self, bot_id: int, duration_sec: float = 15.0):
        """Отправляет бота в кулдаун при TelegramRetryAfter/FloodWait (по умолчанию 15 секунд)."""
        import time
        effective_duration = max(15.0, duration_sec)
        cooldown_until = time.time() + effective_duration
        existing = self.cooldown_bots.get(bot_id, 0.0)
        new_until = max(existing, cooldown_until)
        self.cooldown_bots[bot_id] = new_until
        logger.warning(f"⏳ Bot {bot_id} put on FloodWait cooldown for {effective_duration:.1f}s (until {new_until:.1f})")

    def mark_bot_cooldown_by_bot(self, bot: Bot, duration_sec: float = 15.0):
        """Ставит бота в кулдаун по объекту Bot (извлекая bot_id)."""
        if not bot:
            return
        bot_id = getattr(bot, 'id', None)
        if not bot_id and hasattr(bot, 'token') and ':' in str(bot.token):
            try:
                bot_id = int(str(bot.token).split(':', 1)[0])
            except (ValueError, TypeError):
                pass
        if bot_id:
            self.mark_bot_cooldown(bot_id, duration_sec=duration_sec)

    def is_bot_on_cooldown(self, bot_id: int) -> bool:
        """Проверяет, находится ли бот на временном кулдауне."""
        import time
        return self.cooldown_bots.get(bot_id, 0) > time.time()

    def get_next_bot(self, stream: str = 'ru') -> Tuple[int, Bot]:
        """Возвращает следующего доступного бота для загрузки (Round-Robin с обходом кулдауна)."""
        import time
        # Грузим только запрошенный поток
        self.init_stream(stream)

        target_stream = stream if stream in self.iterators else 'ru'
        if target_stream not in self.iterators:
            # Если запрошенного нет, принудительно грузим RU как фоллбэк
            self.init_stream('ru')
            target_stream = 'ru'

        if target_stream not in self.iterators:
            main_bot_id = getattr(self, '_main_bot_id', None)
            if (
                main_bot_id is not None
                and main_bot_id not in self.disabled_bot_ids
                and main_bot_id in self._shared_bots
            ):
                return main_bot_id, self._shared_bots[main_bot_id]
            raise ValueError(f"No bots available for stream {stream} or ru!")

        now = time.time()
        bots_map = self.bots_map.get(target_stream, {})
        total_bots = len(bots_map)

        # Проверяем ботов по кругу, пропуская находящихся на кулдауне
        best_candidate = None
        earliest_expiry = float('inf')

        for _ in range(max(1, total_bots)):
            bot_id, bot = next(self.iterators[target_stream])
            cooldown_until = self.cooldown_bots.get(bot_id, 0)
            if cooldown_until <= now:
                return bot_id, bot

            if cooldown_until < earliest_expiry:
                earliest_expiry = cooldown_until
                best_candidate = (bot_id, bot)

        # Если все боты на кулдауне, берем того, у кого кулдаун истекает раньше всех
        if best_candidate:
            return best_candidate

        return next(self.iterators[target_stream])

    def get_bot_by_id(self, bot_id: int) -> Optional[Bot]:
        """Ищет бота по ID сперва в кэше, затем по остальным пулам."""
        if bot_id in self._shared_bots:
            return self._shared_bots[bot_id]

        # Если не нашли, придется лениво подгрузить остальные потоки, чтобы найти владельца
        for s in ['ru', 'en', 'jp']:
            if s not in self._loaded_streams:
                self.init_stream(s)
                if bot_id in self._shared_bots:
                    return self._shared_bots[bot_id]
        return None

    def get_all_active_bots(self, prioritize_ready: bool = True) -> List[Bot]:
        """
        Все уникальные живые боты по всем потокам.
        Если prioritize_ready=True, боты не на кулдауне идут первыми.

        Нужен для фолбэка при скачивании файлов: file_id принадлежит выдавшему
        его боту, остальные получают 'file not found', поэтому приходится
        перебирать весь пул.
        """
        import time
        for stream_code in ('ru', 'en', 'jp'):
            self.init_stream(stream_code)

        now = time.time()
        active_items = [
            (bot_id, bot) for bot_id, bot in self._shared_bots.items()
            if bot_id not in self.disabled_bot_ids
        ]
        if not prioritize_ready:
            return [bot for _, bot in active_items]

        ready_bots = []
        cooling_bots = []
        for bot_id, bot in active_items:
            cd_until = self.cooldown_bots.get(bot_id, 0)
            if cd_until <= now:
                ready_bots.append(bot)
            else:
                cooling_bots.append((cd_until, bot))
        cooling_bots.sort(key=lambda x: x[0])
        return ready_bots + [b for _, b in cooling_bots]

    def register_external_bot(self, bot: Optional[Bot]) -> Optional[int]:
        """
        Регистрирует внешний объект Bot (например, из GLOBAL_BOTS для отдельных досок)
        в _shared_bots для кросс-бот скачивания и зеркалирования file_id без создания
        лишних aiohttp-сессий.
        """
        if not bot:
            return None
        bot_id = getattr(bot, 'id', None)
        if not bot_id and hasattr(bot, 'token') and ':' in str(bot.token):
            try:
                bot_id = int(str(bot.token).split(':', 1)[0])
            except (ValueError, TypeError):
                bot_id = None
        if not bot_id or bot_id in self.disabled_bot_ids:
            return None
        if bot_id not in self._shared_bots:
            self._shared_bots[bot_id] = bot
        return bot_id

    def get_download_candidates(
        self,
        primary_bot: Optional[Bot] = None,
        extra_bots: Optional[List[Bot]] = None,
    ) -> List[Bot]:
        """
        Формирует оптимальный список ботов-кандидатов для скачивания медиа:
        1. Владелец файла (если жив и не в кулдауне)
        2. Главный бот (если жив и не в кулдауне)
        3. Другие активные боты пула и досок (extra_bots), готовые к работе
        4. Владелец файла (если был в кулдауне)
        5. Остальные боты в кулдауне (в порядке скорейшего выхода из кулдауна)
        """
        import time
        now = time.time()
        for stream_code in ('ru', 'en', 'jp'):
            self.init_stream(stream_code)

        candidates = []
        seen = set()

        def _get_bid(b):
            bid = getattr(b, 'id', None)
            if not bid and hasattr(b, 'token') and ':' in str(b.token):
                try:
                    bid = int(str(b.token).split(':', 1)[0])
                except (ValueError, TypeError):
                    pass
            return bid or id(b)

        # 1. Primary bot if ready
        if primary_bot:
            p_id = _get_bid(primary_bot)
            if p_id not in self.disabled_bot_ids:
                if self.cooldown_bots.get(p_id, 0) <= now:
                    candidates.append(primary_bot)
                    seen.add(p_id)

        # 2. Main bot if ready and not seen
        main_bot = self.get_main_bot()
        if main_bot:
            m_id = _get_bid(main_bot)
            if m_id not in seen and m_id not in self.disabled_bot_ids:
                if self.cooldown_bots.get(m_id, 0) <= now:
                    candidates.append(main_bot)
                    seen.add(m_id)

        # 3. All other active ready bots (pool + external board bots)
        cooling = []
        combined_items = list(self._shared_bots.items())
        if extra_bots:
            for eb in extra_bots:
                if not eb:
                    continue
                eb_id = _get_bid(eb)
                if eb_id not in self._shared_bots:
                    combined_items.append((eb_id, eb))

        for b_id, b in combined_items:
            if b_id in seen or b_id in self.disabled_bot_ids:
                continue
            cd_until = self.cooldown_bots.get(b_id, 0)
            if cd_until <= now:
                candidates.append(b)
                seen.add(b_id)
            else:
                cooling.append((cd_until, b_id, b))

        # 4. If primary bot was on cooldown, add it before other cooling bots
        if primary_bot:
            p_id = _get_bid(primary_bot)
            if p_id not in seen and p_id not in self.disabled_bot_ids:
                candidates.append(primary_bot)
                seen.add(p_id)

        # 5. Cooling bots ordered by expiration
        cooling.sort(key=lambda x: x[0])
        for _, b_id, b in cooling:
            if b_id not in seen:
                candidates.append(b)
                seen.add(b_id)

        return candidates

    async def download_media_bytes_with_pool(
        self,
        file_id: str,
        primary_bot: Optional[Bot] = None,
        owner_id: Optional[int] = None,
        extra_bots: Optional[List[Bot]] = None,
        timeout_per_bot: float = 10.0,
        max_attempts: int = 12,
    ) -> Optional[bytes]:
        """
        Скачивает байты медиа по Telegram file_id, перебирая бота-владельца,
        основного бота, переданных extra_bots (GLOBAL_BOTS) и весь пул ботов.
        Автоматически обрабатывает FloodWait (кулдаун) и кросс-бот отказы.
        """
        import io
        from aiogram.exceptions import (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNetworkError,
            TelegramRetryAfter,
            TelegramUnauthorizedError,
        )

        def _extract_bot_id(b) -> Optional[int]:
            raw_id = getattr(b, 'id', None)
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                return raw_id
            tok = getattr(b, 'token', None)
            if isinstance(tok, str) and ':' in tok:
                try:
                    return int(tok.split(':', 1)[0])
                except (ValueError, TypeError):
                    return None
            return None

        if not file_id or not isinstance(file_id, str) or file_id.startswith("<"):
            logger.debug("download_media_bytes_with_pool skipped invalid file_id=%r", str(file_id)[:24] if file_id else file_id)
            return None

        owner_bot = None
        if owner_id:
            owner_bot = self.get_bot_by_id(owner_id)
            if not owner_bot and extra_bots:
                for eb in extra_bots:
                    if _extract_bot_id(eb) == owner_id:
                        owner_bot = eb
                        break

        candidates = self.get_download_candidates(
            primary_bot=owner_bot or primary_bot,
            extra_bots=extra_bots,
        )
        if primary_bot and primary_bot not in candidates:
            p_bid = _extract_bot_id(primary_bot)
            if p_bid is None or p_bid not in self.disabled_bot_ids:
                candidates.insert(0, primary_bot)
            else:
                logger.debug("Skipping disabled primary_bot %s for file_id=%s", p_bid, file_id[:24])

        if not candidates:
            logger.warning(
                "download_media_bytes_with_pool: no active candidate bots for file_id=%s (owner_id=%s)",
                file_id[:24], owner_id,
            )
            return None

        failures: List[str] = []
        attempted = 0
        for bot_inst in candidates[:max_attempts]:
            attempted += 1
            bid = _extract_bot_id(bot_inst)
            bid_label = str(bid) if bid is not None else "unknown"
            try:
                buf = io.BytesIO()
                if hasattr(bot_inst, 'download') and callable(bot_inst.download):
                    try:
                        await asyncio.wait_for(bot_inst.download(file_id, destination=buf), timeout=timeout_per_bot)
                    except (
                        TelegramRetryAfter,
                        asyncio.TimeoutError,
                        TelegramBadRequest,
                        TelegramForbiddenError,
                        TelegramNetworkError,
                        TelegramUnauthorizedError,
                    ):
                        raise
                    except Exception as dl_err:
                        logger.warning(
                            "Unexpected error in bot.download (bot=%s, file_id=%s): %s: %s; trying get_file fallback",
                            bid_label, file_id[:24], type(dl_err).__name__, dl_err,
                        )
                        failures.append(f"bot={bid_label}:download_{type(dl_err).__name__}")
                if buf.tell() == 0 and hasattr(bot_inst, 'get_file') and hasattr(bot_inst, 'download_file'):
                    tg_file = await asyncio.wait_for(bot_inst.get_file(file_id), timeout=timeout_per_bot)
                    if tg_file and getattr(tg_file, 'file_path', None):
                        await asyncio.wait_for(bot_inst.download_file(tg_file.file_path, destination=buf), timeout=timeout_per_bot)
                buf.seek(0)
                data = buf.read()
                if data:
                    return data
                failures.append(f"bot={bid_label}:empty_response")
            except TelegramUnauthorizedError as e:
                logger.error(
                    "🚨 Bot %s returned Unauthorized during download (file_id=%s): %s",
                    bid_label, file_id[:24], e,
                )
                failures.append(f"bot={bid_label}:unauthorized")
                if bid is not None:
                    self.mark_bot_dead(bid)
                continue
            except TelegramRetryAfter as e:
                retry_sec = float(getattr(e, 'retry_after', 15) or 15)
                self.mark_bot_cooldown_by_bot(bot_inst, duration_sec=retry_sec)
                failures.append(f"bot={bid_label}:429({retry_sec:.0f}s)")
                continue
            except TelegramBadRequest as e:
                err_text = str(e)
                err_low = err_text.lower()
                if "file is too big" in err_low or "file_too_big" in err_low:
                    logger.warning(
                        "⚠️ Media file is too big for Telegram Bot API download (file_id=%s, bot=%s): %s",
                        file_id[:24], bid_label, err_text,
                    )
                    failures.append(f"bot={bid_label}:file_too_big")
                    break
                logger.debug(
                    "TelegramBadRequest downloading file_id=%s via bot=%s: %s",
                    file_id[:24], bid_label, err_text,
                )
                failures.append(f"bot={bid_label}:bad_request({err_text[:60]})")
                continue
            except asyncio.TimeoutError:
                logger.debug(
                    "Timeout (%.1fs) downloading file_id=%s via bot=%s",
                    timeout_per_bot, file_id[:24], bid_label,
                )
                failures.append(f"bot={bid_label}:timeout({timeout_per_bot:.1f}s)")
                continue
            except TelegramForbiddenError as e:
                logger.debug(
                    "TelegramForbiddenError downloading file_id=%s via bot=%s: %s",
                    file_id[:24], bid_label, e,
                )
                failures.append(f"bot={bid_label}:forbidden({str(e)[:60]})")
                continue
            except TelegramNetworkError as e:
                logger.debug(
                    "TelegramNetworkError downloading file_id=%s via bot=%s: %s",
                    file_id[:24], bid_label, e,
                )
                failures.append(f"bot={bid_label}:network({str(e)[:60]})")
                continue
            except Exception as e:
                logger.warning(
                    "Unexpected error downloading file_id=%s via bot=%s: %s: %s",
                    file_id[:24], bid_label, type(e).__name__, e,
                    exc_info=True,
                )
                failures.append(f"bot={bid_label}:{type(e).__name__}")
                continue

        logger.warning(
            "download_media_bytes_with_pool failed for file_id=%s after %d/%d bot(s): %s",
            file_id[:24], attempted, len(candidates), "; ".join(failures[:12]),
        )
        return None

    def get_main_bot(self) -> Optional[Bot]:
        """Возвращает главного опрашиваемого бота (BOT_TOKEN), с фолбэком на RU пул."""
        main_bot_id = getattr(self, '_main_bot_id', None)
        if main_bot_id and main_bot_id not in self.disabled_bot_ids:
            main_bot = self._shared_bots.get(main_bot_id)
            if main_bot is not None:
                return main_bot
        self.init_stream('ru')
        ru_bots = self.bots_map.get('ru')
        if ru_bots:
            return next(iter(ru_bots.values()))
        if self.all_bots:
            return self.all_bots[0]
        return None

    def is_upload_only_bot(self, bot: object) -> bool:
        """Проверяет, является ли бот неопрашиваемым воркером из UPLOAD_BOT_POOL."""
        if not bot:
            return False
        bot_id = getattr(bot, 'id', None)
        if not bot_id and hasattr(bot, 'token') and ':' in str(bot.token):
            try:
                bot_id = int(str(bot.token).split(':', 1)[0])
            except (ValueError, TypeError):
                return False
        if not bot_id or bot_id == getattr(self, '_main_bot_id', None):
            return False
        return any(bot_id in stream_bots for stream_bots in self.bots_map.values())

    def mark_bot_dead(self, bot_id: int):
        """Помечает бота как неактивного (logged out) и удаляет из всех пулов и итераторов."""
        if bot_id in self.disabled_bot_ids:
            return

        self.disabled_bot_ids.add(bot_id)
        logger.warning(f"🚨 Bot {bot_id} is logged out/dead. Disabling across all streams.")
        self._save_dead_bots_cache()

        # Удаляем из кэша уникальных ботов
        bot = self._shared_bots.pop(bot_id, None)
        if bot:
            if bot in self.all_bots:
                self.all_bots.remove(bot)
            # Закрываем сессию асинхронно с проверкой наличия event loop.
            # Через spawn_task, а не голым loop.create_task: цикл событий
            # держит на задачу только СЛАБУЮ ссылку, и задача без своей
            # ссылки может быть собрана сборщиком мусора прямо во время
            # выполнения. Тогда сессия aiohttp мёртвого бота не закрывалась
            # бы никогда - утечка сокета и памяти на каждом разлогине.
            # Ровно для этого в проекте есть task_manager, через него идут
            # все 162 остальные фоновые задачи; это место было единственным
            # в обход. Он же логирует падение с именем задачи.
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                logger.warning(
                    "No running event loop while closing session for disabled bot %s; session will remain unclosed until shutdown.",
                    bot_id,
                )
            else:
                from common.task_manager import spawn_task
                spawn_task(self._close_bot_session(bot), name=f"close_bot_session_{bot_id}")

        # Удаляем из bots_map во всех регионах и перестраиваем итераторы
        emptied_non_ru_streams: List[str] = []
        for stream_code, bots in self.bots_map.items():
            if bot_id in bots:
                del bots[bot_id]
                bots_list = list(bots.items())
                if bots_list:
                    self.iterators[stream_code] = itertools.cycle(bots_list)
                    logger.info(f"🔄 Rebuilt iterator for '{stream_code}', remaining: {len(bots_list)}")
                else:
                    self.iterators.pop(stream_code, None)
                    logger.warning(f"⚠️ No active bots left for stream '{stream_code}'!")
                    if stream_code != 'ru':
                        emptied_non_ru_streams.append(stream_code)
        for stream_code in emptied_non_ru_streams:
            self._fallback_stream_to_ru(stream_code)

    def mark_bot_dead_by_token(self, token: str):
        """Вспомогательный метод для удаления бота по токену."""
        if not token or ':' not in str(token):
            return
        try:
            bot_id = int(str(token).split(':', 1)[0])
            self.mark_bot_dead(bot_id)
        except (TypeError, ValueError) as e:
            logger.warning(
                "Could not parse bot_id from token '%s' in mark_bot_dead_by_token: %s",
                secret_fingerprint(token), e,
            )

    async def _close_bot_session(self, bot: Bot):
        try:
            await bot.session.close()
            logger.info("🔌 Closed session for disabled bot")
        except Exception as e:
            logger.error(f"Error closing disabled bot session: {e}", exc_info=True)

    async def close_all(self):
        logger.info("🔌 Closing all bot sessions...")
        for bot in self.all_bots:
            try:
                await bot.session.close()
            except Exception as e:
                logger.warning(
                    "Error closing bot session (bot_id=%s): %s: %s",
                    getattr(bot, "id", "?"), type(e).__name__, e,
                )
        # Windows Proactor loop drain delay for SSL transports
        await asyncio.sleep(0.250)

# Создаем глобальный экземпляр
try:
    global_bot_pool = MultiStreamBotPool()
except Exception as e:
    logger.critical("Failed to init BotPool: %s", e, exc_info=True)
    global_bot_pool = None
