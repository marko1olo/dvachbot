# dvachbot / tgach.top — Project Agent Rules (SSOT)

**Stack:** Python 3.13 (`requires-python >= 3.11`), `asyncio`, `aiogram >= 3.10.0, < 3.23.0` (`aiogram 3.x` ONLY), `aiosqlite >= 0.20.0` (SQLite WAL), `FastAPI == 0.111.0` + `uvicorn[standard] == 0.30.1` (`site_tgach`, порт `8000`), Jinja2 `3.1.6` SSR (31 шаблон в `site_tgach/templates/`) + Vanilla JS (`main.src.js` -> `main.js`/`main.min.js` + `.gz`) + Vanilla CSS (`style.src.css` -> `style.css`/`style.min.css` + `.gz`), multi-provider LLM cascade (AgentRouter `deepseek-v4.1-flash` + Google Gemini + Groq + опционально OpenRouter/OpenAI + extractive fallback).
**DB:** `dvach_bot.db` (SQLite WAL mode). Конфиг: `common/config.py`.
**Канонический корень кода и Git:** `C:\dev\dvachbot` (вспомогательная workspace-директория в Antigravity: `C:\Users\danat\Desktop\dvachbot`).
**SSOT:** `GEMINI.md` | `AGENTS.md` | `CLAUDE.md` | `.agents/AGENTS.md` | `.agents/DATABASE.md` | `.agents/LLM_CASCADE_AND_MODERATION.md` | `.agents/ECONOMY_AND_RTP.md` | `.agents/COMMANDS_AND_TESTS.md` | `.agents/rules/MANDATE.md` | `.agents/rules/ai_assistant.md`.

Эти правила переопределяют / расширяют глобальный `C:\Users\danat\.gemini\config\AGENTS.md` для этого проекта.

## ОПЕРАЦИОННЫЙ ПРОТОКОЛ (P0–P3 & ИНСТРУМЕНТЫ)
Уровень|Правило|Фокус задач
---|---|---
**P0 БЛОКЕР**|Стоп. Сначала сюда.|Грязный worktree, падение `start_bot.bat`/`bot_watchdog.py`/`start_site.bat`, сбой SQLite WAL/`db_transaction`/`LazyLock`, утечки секретов, слом `isolated_test_db` или `tools/selfcheck.py`
**P1 ГНИЛЬ**|После P0.|Гонки `shared_state`/`asyncio.Lock`, блокирующие I/O в `async def`, регрессии RTP/EV лутбоксов/сейфов/аукционов/гардероба, поломка `user_country` или 429-бан LLM-каскада
**P2 ДОЛГ**|При закрытых P0.|Фантомные тесты, тихие `except: pass`, техдолг `ruff`/`mypy`, расслоение мега-модулей (`main.py`, `common/database.py`, `ai_manager.py`), аудит `site_tgach/` SSR/XSS/SSRF и синхронизация `.src.`/`.min.`/`.gz`
**P3 ПЛАНОВОЕ**|Финал волны.|Регрессионные прогоны групп тестов (`pytest`), `tools/selfcheck.py`, чистка временных файлов и синхронизация документации

- **Worktree & Git:** В общем worktree L1 коммитит и пушит сериализованно (`Single-Writer L1`, `git add <file>` в `main`, без `git add .` и без веток в работе роя; синхронный push в `origin`/`github` и `gitlab`). Воркеры сдают L1 список изменённых путей и прогнанных таргетных тестов. Учитывать, что `core.hooksPath` настроен глобально на машине.
- **Разведка (`agy-fast` + `codebase-memory`):** Для графа вызовов, blast-radius и 2FP использовать `codebase-memory` (`trace_path`, `search_graph`, `detect_changes`; **бан `search_code`/`get_file_outline`/`get_code_snippet`**). Перед чтением неизвестных `>300L` / `>=3` файлов — `quick_outline` / `read_slices`; батчить `>=2` поисков/правок/команд в `agy-fast` (`batch_search`, `apply_edits`, `run_checks compact`).

---

## 1. АРХИТЕКТУРА — LAYOUT МОДУЛЕЙ (КАНОНИЧЕСКИЙ)

### Бот-ядро и процессы (корень `C:\dev\dvachbot`)
| Файл | Ответственность |
|------|----------------|
| `main.py` (`34,940`L, `~1.9 MB`) | Главный процесс бота (`aiogram 3.x` `Dispatcher`, роутеры, `DeduplicationMiddleware`, `BoardMiddleware`, `MultiLangMiddleware`, `CallbackAnswerGuardMiddleware`), `_fallback_router` ДО `message_router`, `_RawHealthcheckServer` на порту `8080`, `bot.lock`, `bot.stop`/`bot.restart` |
| `ai_manager.py` (`6,155`L, `~480 KB`) | Оркестрация персона-ответов, роастов и саммари в боте (`router`, `_ROAST_IN_FLIGHT`, `schedule_persona_reply`, вызывает `summarize_text_with_hf`) |
| `summarize.py` (`1,562`L, `~76 KB`) | **Главный LLM cascade** — AgentRouter (`deepseek-v4.1-flash`) + Google Gemini + Groq + OpenRouter/OpenAI + extractive fallback (`common/extractive_summary.py`). `GROQ_CONFIG`, `_get_persona_semaphore()`, `_key_cooldowns`, `_key_model_cooldowns`, `_key_global_cooldowns`, `_provider_cooldowns`, `_model_cooldowns`, `get_shared_http_client()` |
| `bot_watchdog.py` (`931`L) | Внешний супервизор (`start_bot.bat`): `supervisor.lock`, QuickEdit disable, `logs/bot_stdout_utf8.log` (ротация 25 MB), `logs/bot_heartbeat.json`, HTTP probe `127.0.0.1:8080/healthz`, soft drain (`bot.restart`, RSS >= 2.6 GB, 05:00 UTC) |
| `shared_state.py` (`1,281`L) | Глобальное async-состояние (`BoundedDict`, `BoundedDefaultDict`, `message_queues`). Мутации — только через `asyncio.Lock` / `LazyLock` |
| `wardrobe_engine.py` (`1,745`L) | Экипировка, сет-бонусы (`SET_BONUSES`), `get_wardrobe_total_stats()` с TTL (`is_permanent or expires > now`) и durability |
| `combat_moderation_engine.py` (`789`L) | `calculate_combat_duration_and_backfire()`, защита `/rob`, `/shoot`, `/partyvan`, `/shit`, `/curse`, `combat_moderation_router` |
| `lootbox_engine.py` (`1,045`L) | `roll_trash_lootbox()`, `roll_gold_safe()`, `roll_whale_safe()`, `TRASH_ITEMS`, `PREMIUM_JUNK`, `LOOTBOX_ABU_BURN_RATE = 0.50`, `LOOTBOX_PITY_THRESHOLD = 10`, cashback, `lootbox_in_flight_guard()` |
| `whale_economy_engine.py` (`1,209`L) | Whale safes (`50000 * 1.5^n`, 70% burn), `create_auction()`, `place_auction_bid()`, `finish_active_auctions()` (100% burn), `process_daily_wealth_tax()` (100% burn), `execute_oligarch_raid()` (70% burn / 30% пролетариям) |
| `auction_engine.py` (`1,192`L) | `auction_router` (`/auction`, `/bid`, `/whale_safe`, `/raid_oligarch`), `auction_bid_in_flight_guard()`, `check_bid_debounce()`, нотификации |
| `bank_engine.py`, `market_engine.py`, `economy_extension.py` | Банк, P2P-рынок, расширение экономики (`economy_router`) |
| `delivery_manager.py`, `archive_manager.py`, `extreme_defense_engine.py` | Приоритетная/durable доставка постов, 4-tier archive failover, экстренная модерация (`execute_extreme_lockdown`, `send_safety_review_to_admins`) |
| `post_helpers.py` | `format_header()`, `_format_post_text()`, форматирование постов/тредов |

### Common (общие модули)
| Файл | Ответственность |
|------|----------------|
| `common/database.py` (`11,833`L, `~542 KB`) | **Весь SQL-слой**: `initialize_database()`, `_create_tables()`, `_apply_migrations()`, все CRUD-функции, FTS, индексы |
| `common/db_pool.py` (`986`L) | `get_pool()`, `LazyLock` (`db_lock`, `WATCHDOG_TIMEOUT_SEC = 35.0`, `prioritized()`), `db_transaction` (`BEGIN IMMEDIATE` / `SAVEPOINT` + `asyncio.shield`), `db_sleep()`, `safe_begin_immediate()`, `safe_commit()`, `safe_rollback()`, `wal_checkpoint_truncate()` |
| `common/config.py` (`212`L) | `DB_NAME`, `ADMIN_IDS`, `SITE_PUBLIC_BASE_URL`, `AGENTROUTER_BASE_URL`, `AGENTROUTER_MODEL`, `STORAGE_CHANNELS`, 4-tier `get_archive_seed_config()`, все `BOT_*` константы из `.env` |
| `common/token_pool.py` (`411`L) | `TokenRotator`: `hf_pool`, `groq_pool`, `google_pool`, `agentrouter_pool`, `hf_accounts` (`HfPairRotator`) |
| `common/bot_pool.py` (`511`L) | `global_bot_pool` (`MultiStreamBotPool`) — пул Telegram-ботов по потокам `ru`/`en`/`jp`, `download_media_bytes_with_pool()` |
| `common/work_engine.py` (`2,485`L, `~291 KB`) | `execute_job_action()`, смены, усталость, дроп лутбоксов, штрафы |
| `common/task_manager.py` (`307`L) | `spawn_task()` (хранит strong refs), `install_proactor_safety_net()` (защита от WinError 10054) |
| `common/spam_filter.py`, `common/text_utils.py`, `common/html_utils.py`, `common/text_chunker.py` | Антиспам, `clean_ai_thinking()`, `clean_html_for_tg()`, `balance_html_tags()`, `safe_html_truncate()` |
| `common/secret_redaction.py` (`71`L) | `redact_secrets()`, `secret_fingerprint()`, `install_logging_redaction()` |
| `handlers/message_router.py` | Catch-all роутер входящих сообщений, реакции (`handle_message_reaction`) |

### site_tgach/ (веб-сервер — ОТДЕЛЬНЫЙ ДОМЕН)
| Файл | Ответственность |
|------|----------------|
| `site_tgach/main.py` (`12,376`L) | FastAPI-сервер сайта `tgach.top` (`uvicorn site_tgach.main:app --host 127.0.0.1 --port 8000`, `ORJSONResponse`, `lifespan` с `SITE_DB_MAINTENANCE_ENABLED`, `BlockBadBots`, `LimitUploadSize` 250 MB, `country_cookie_middleware`) |
| `site_tgach/vision.py` (`894`L) | Vision cascade (`VISION_CONCURRENCY = 3`, `prepare_image_for_groq` с `Image.MAX_IMAGE_PIXELS = 16_000_000`, `detect_high_skin_ratio()`, `TAGGER` Groq-first vs site Gemini-first) |
| `site_tgach/neuro_moderator.py` (`658`L) | `GROQ_MODELS = ["qwen/qwen3.8-27b"]` (только текст; при `has_images=True` байпасит Groq в Gemini Vision fallback), `TAGGING_PROMPT`, `DEEP_CHECK_PROMPT`, `_get_deep_check_semaphore()` (`2`), `GROQ_TIMEOUT = 45.0`, `run_deep_check()` |
| `site_tgach/tagging_worker.py` (`1,705`L) | Фоновый worker теггинга (`BATCH_SIZE = 1`, `GROQ_TIMEOUT = 40.0`, `TERMINAL_TAGS`); вызывает `describe_image` (`vision.py`) и `run_deep_check` (`neuro_moderator.py`) |
| `site_tgach/neuro_poster.py` (`716`L) | `AI_CONFIG["model"] = "qwen/qwen3.8-27b"`, `_execute_groq_post()`, Gemini fallback, анти-слоп системные промпты `ru`/`en`/`jp` |
| `site_tgach/importer.py` (`1,382`L), `site_tgach/mirror_worker.py` (`650`L), `site_tgach/mtproto_client.py` (`358`L) | Импорт с внешних имиджборд (`ALLOWED_IMPORT_DOMAINS`), CDN-зеркалирование (`catbox`, `freeimage`, `pixhost`, `imgbb`, `zeroxzero`), MTProto |
| `site_tgach/hf_batcher.py` (`287`L) | HuggingFace dataset batching (`BATCH_SIZE = 77`, `proxy_env`) |
| `site_tgach/security.py` (`562`L) | PoW (`verify_pow`), `WHITELISTED_WELL_KNOWN`, `should_trap_bot()`, `is_safe_url()` (SSRF-защита), `verify_telegram_webapp_data()` |
| `site_tgach/admin_config.py` (`15`L) | Прокси к `common.config.ADMIN_IDS` и `site_tgach.security.IP_BAN_LIST` |

**КРИТИЧЕСКИ:** `site_tgach/` и Telegram-бот (`main.py`, `handlers/`, `ai_manager.py`, `delivery_manager.py`) — **два разных домена**. Не импортировать бот-хэндлеры/Dispatcher в `site_tgach/` и веб-роуты в бот; общий код — строго через `common/`.

---

## 2. LLM — МОДЕЛИ, КАСКАДЫ И API КЛЮЧИ

### Текущие модели и маршрутизация в коде (читай перед правкой!)
- `summarize.py` (`dispatch_llm_completion` / `_summarize_inner`):
  - Default / `deepseek` / `agentrouter`: `#1` `DEFAULT_AGENTROUTER_MODEL` (`os.getenv("AGENTROUTER_MODEL", "deepseek-v4.1-flash")` через `/responses` + OpenAI fallback с `User-Agent: opencode/1.18.25`), затем Gemini (`gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-3-flash-preview`, `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-helium`), затем Groq (`qwen/qwen3.8-27b`, `openai/gpt-oss-120b`, `openai/gpt-oss-20b`), затем `gemma-4-31b-it` + опционально OpenRouter/OpenAI, в конце extractive summary fallback (`generate_extractive_summary`).
  - `persona` / `persona_gemini`: weighted random из `gemini-3-flash-preview` (0.35), `gemini-4-hydrogen` (0.25), `deepseek-v4.1-flash` (0.25), `gemini-helium` (0.15) -> второй провайдер на `#2` -> `gemini-3.8-flash` -> `gemini-3.6-flash` -> Groq/Flash-Lite/`gemma-4-31b-it`.
- `site_tgach/neuro_moderator.py` → `GROQ_MODELS = ["qwen/qwen3.8-27b"]` (при наличии картинок `has_images=True` байпасит text-only Groq в Gemini Vision: `gemini-3.1-flash-lite`, `gemini-3.5-flash-lite`, `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.6-flash`).
- `site_tgach/vision.py` → Gemini-first (high-skin `TAGGER` Groq-first): `["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]` + `qwen/qwen3.8-27b` (`VISION_MODEL_FALLBACKS = {}`).
- `site_tgach/neuro_poster.py` → `AI_CONFIG["model"] = "qwen/qwen3.8-27b"`, native Gemini fallback `["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]`.
- `common/tts_engine.py` → 50/50 Gemini TTS (`gemini-3.8-flash-tts`, `gemini-3.8-flash-lite-tts`, `gemini-3.1-flash-tts-preview`, `gemini-2.5-flash-preview-tts`, wall-clock budget `24s`) ↔ offline Piper (`ruslan`/`dmitri`).
- `common/token_pool.py` → `hf_pool`, `groq_pool`, `google_pool`, `agentrouter_pool`, `hf_accounts`.

### Groq-модели
| Статус | Модель |
|--------|--------|
| ✅ Production | `llama-3.3-70b-versatile`, `llama-3.1-8b-instant`, `openai/gpt-oss-120b`, `openai/gpt-oss-20b` |
| ⚠️ Preview (живые!) | `qwen/qwen3.8-27b`, `qwen/qwen3.6-27b` — НЕ ТРОГАТЬ без проверки |
| ❌ Dead | `llama-3.2-90b-vision-preview`, `qwen-2.5-32b` |

### Gemini-модели (квоты AI Studio per-project, 13 ключей)
| Лимит | Модель |
|-------|--------|
| 30 RPM / 14.4K RPD | `gemma-4-31b-it`, `gemma-4-26b-a4b-it` |
| 15 RPM / 500 RPD | `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite` |
| 5 RPM / 20 RPD | `gemini-3-flash-preview`, `gemini-4-hydrogen`, `gemini-helium`, `gemini-3.8-flash`, `gemini-3.6-flash` |
| 3 RPM / 10 RPD (TTS) | `gemini-3.8-flash-tts`, `gemini-3.8-flash-lite-tts`, `gemini-3.1-flash-tts-preview`, `gemini-2.5-flash-preview-tts` |
| ❌ Dead / Unlisted | `gemini-3.7-flash`, `gemini-3.5-flash`, `gemini-2.5-flash`, `gemini-2.5-flash-lite`, `gemini-2.0-flash`, `gemini-1.5-flash` |

### Различай HTTP-ошибки LLM:
- `400 "has been decommissioned"` → модель мёртвая → убрать из конфига
- `429 Too Many Requests` → rate limit, модель ЖИВАЯ → **НЕ УДАЛЯТЬ** (пер-модельный cooldown в `summarize.py` / `token_pool.py`)
- `401` / `403 "Your project has been denied access"` → API KEY забанен (не модель!) → убрать/отправить в глобальный cooldown (`ban_token` / `_key_global_cooldowns`) и очистить `.env*`
- `400 "Penalty is not enabled"` (Gemini Flash/Lite) → авто-ретрай без penalties (`_call_gemini_native_rest`)

### Файлы с конфигами моделей и ключами:
```
summarize.py                  — GROQ_CONFIG, DEFAULT_AGENTROUTER_MODEL, Gemini/Groq/AgentRouter cascade
site_tgach/vision.py          — TAGGER/site vision cascade, VISION_MODEL_FALLBACKS
site_tgach/neuro_moderator.py — GROQ_MODELS, DEEP_CHECK_PROMPT, TAGGING_PROMPT
site_tgach/neuro_poster.py    — AI_CONFIG, Gemini fallback
.env / .envgoogle / .envgroq / .envagentrouter — API-ключи (секреты НЕ читать вслух/не коммитить!)
common/token_pool.py          — hf_pool, groq_pool, google_pool, agentrouter_pool, hf_accounts
```

**Перед изменением model-конфигов:** `git log --oneline -20`

### Semaphore-логика (критично!):
В `summarize.py` есть `_get_persona_semaphore()` (`asyncio.Semaphore(1)`, loop-aware) — ограничение до 1 параллельного LLM-вызова персоны. В `neuro_moderator.py` — `_get_deep_check_semaphore()` (`asyncio.Semaphore(2)`), в `vision.py` — `_get_vision_semaphore()` (`VISION_CONCURRENCY = 3`). Это **намеренно** — защита от 429 и банов ключей. Не убирать без расчёта нагрузки.

---

## 3. DATABASE (`aiosqlite` WAL)

**Главный файл:** `common/database.py` — `11,833` строк, `~542 KB`. Искать участок через `agy-fast`/`rg`, читать нужный блок целиком.

### Транзакционные примитивы (из `common/db_pool.py`):
```python
db_transaction       # contextmanager: BEGIN IMMEDIATE (или SAVEPOINT при вложенности) + asyncio.shield COMMIT/ROLLBACK
db_lock              # LazyLock (реентерабельный, WATCHDOG_TIMEOUT_SEC=35.0, priority=True через .prioritized())
db_sleep             # безопасный sleep с отпусканием db_lock и приоритетным возвратом
safe_begin_immediate # ручной BEGIN IMMEDIATE с retry и сбросом осиротевших транзакций
safe_commit          # COMMIT с проверкой is_owned_by_current_task()
safe_rollback        # ROLLBACK под asyncio.shield
get_pool()           # aiosqlite connection (isolation_level=None, WAL, busy_timeout=15000, foreign_keys=ON)
wal_checkpoint_truncate() # принудительный TRUNCATE с таймаутом 5.0s
```

### Правила:
1. **Atomic transactions обязательны:** Любая мутация нескольких таблиц (баланс + инвентарь + аукцион/лог) — только через `db_transaction`. Bare SQL вне транзакции при записи — запрещено. Учитывать `WATCHDOG_TIMEOUT_SEC = 35.0` у `LazyLock` (не держать `db_lock` через долгие внешние `await` / HTTP-запросы!).
2. **WAL-специфика:** Конкурентное чтение ✅, серийная запись через `db_lock` ✅. Не использовать `EXCLUSIVE` lock без нужды.
3. **Никогда не писать напрямую** в `dvach_bot.db` из скриптов-разведчиков или тестов — только через официальные функции `common/database.py` (в тестах — через `isolated_test_db`).
4. **Soft overdraft:** При дефиците баланса/склада — предупреждение, не краш транзакции. Пользователь не должен попадать в тупик.
5. **Schema changes:** Только через идемпотентный миграционный код внутри `initialize_database()` (`_create_tables`, `_apply_migrations`, `_create_indices`, `_create_triggers`). Никаких прямых `ALTER TABLE` в REPL/scratch. Проверять схемой через `.\venv\Scripts\python.exe tools\selfcheck.py sql growth`.
6. **Индексы:** `user_id`, `created_at`, `chat_id` в горячих запросах — обязан быть индекс. Проверять через `EXPLAIN QUERY PLAN`.
7. **SQLite LIMIT:** `SQLITE_LIMIT_VARIABLE_NUMBER = 32766`. При `IN (?, ...)` с > 500 параметров — чанковать (`tools/selfcheck.py invars` проверяет это).

---

## 4. ASYNCIO, AIOGRAM 3.x & WATCHDOG SAFETY

1. **Blocking calls в async-хэндлерах — запрещены:** Нет `time.sleep()`, нет синхронного `requests`. Только `asyncio.sleep()`, `aiohttp`, `httpx.AsyncClient` (проверяется через `verification_scripts/async_blocking_audit.py`).
2. **`get_shared_http_client()`** в `summarize.py` — переиспользуй, не создавай новые `AsyncClient` в каждом вызове (клиент привязан к текущему event loop и регистрируется в `task_manager`).
3. **Aiogram 3.x и порядок роутеров:** Проект использует строго `aiogram >= 3.10.0, < 3.23.0` (`Router`, `Dispatcher`, `BaseMiddleware`, `DefaultBotProperties`). Обрабатывай `TelegramRetryAfter`, `TelegramForbiddenError`, `TelegramBadRequest` (`message is not modified`). В `main.py` `_fallback_router` (ловит неизвестные `/команды`) обязан регистрироваться ПОСЛЕ всех функциональных роутеров и строго ДО `message_router` (catch-all постов).
4. **Timeouts обязательны:** HTTP-вызовы к LLM: `read=60.0s` (`summarize.py`, для Gemini `30.0s`, AgentRouter `45.0s`), `GROQ_TIMEOUT = 45.0` (`neuro_moderator.py`), `GROQ_TIMEOUT = 40.0` (`tagging_worker.py`), `GROQ_HTTP_TIMEOUT_SECONDS = 30` (`vision.py`). Не убирать.
5. **Semaphore anti-spam:** `_get_persona_semaphore()` (`1`), `_get_deep_check_semaphore()` (`2`), `_get_vision_semaphore()` (`3`).
6. **`shared_state.py` мутации:** Только через `asyncio.Lock` / `LazyLock`. Никаких гонок при записи.
7. **`task_manager.py`:** `spawn_task()` — для всех fire-and-forget coroutines (иначе GC соберёт слабую ссылку на task до завершения!). На Windows `task_manager.py` также вешает `install_proactor_safety_net()`.
8. **Watchdog & Shutdown:** `bot_watchdog.py` проверяет `logs/bot_heartbeat.json` (`45s`) и `http://127.0.0.1:8080/healthz`. Управляемая остановка — `bot.stop` (`stop_bot.bat`, дренирует RAM-очереди до `930s`), мягкий рестарт — непустой `bot.restart` (0-байтовый файл игнорируется и удаляется!).

---

## 5. VPN / GEO-ЛОГИКА (`user_country`) И ФРОНТЕНД `site_tgach/`

**3 независимых механизма — не смешивать и не путать (`site_tgach/static/js/main.src.js` & `site_tgach/main.py`):**

| Механизм | `localStorage` key | Триггер | Частота |
|----------|--------------------|---------|---------|
| `welcome-modal` | `welcome_v5` | Первый вход | Один раз |
| Toast-алерт | `ru_vpn_alert_shown` | `fetch('/api/is-ru')` → `is_ru: true` | Раз в 24ч |
| `VpnManager` | `vpn_disclaimer_ts` | Кука `user_country=RU` | Каждые 12ч |

- **ЗАКОН:** Кука `user_country` в `country_cookie_middleware` (`site_tgach/main.py`) ОБЯЗАНА быть `httponly=False` (`samesite="lax"`). Если поставить `httponly=True` — JS-логика `VpnManager` её не увидит, гео-фильтры сломаются, RU-пользователи не получат VPN-инструкцию.
- **Источник гео-данных:** `site_tgach/GeoLite2-Country.mmdb` (MaxMind GeoIP2 через `geoip2==5.2.0`). Не удалять и не подменять вручную.
- **Статика JS/CSS:** В `site_tgach/static/js/` и `site_tgach/static/css/` лежат исходники (`main.src.js`, `style.src.css`) и производные (`main.js`, `main.min.js`, `main.js.gz`, `main.min.js.gz`, `style.css`, `style.min.css`, `style.css.gz`, `style.min.css.gz`). При правках JS/CSS обязательно синхронизировать все производные файлы и `.gz`, иначе Uvicorn/прокси отдаст старую версию!
- **UI-пруф `site_tgach/`:** При изменениях в `site_tgach/templates/*.jinja2`, `style.src.css`, `main.src.js` поднимать локальный стенд `http://127.0.0.1:8000/` и снимать скриншоты (Desktop Light/Dark `1440x900` + Mobile `390x844`), открывая PNG через `read_file` (при `>=150k` токенов — через лёгкого субагента): 0 обрезаний `...`, 0 паразитного горизонтального скролла, рабочие модалки/треды/каталог/overboard.

---

## 6. МАТЕМАТИКА ЭКОНОМИКИ И БОЕВКИ (RTP / EV / ABU FUND ЗАКОНЫ)

**Критический инвариант.** Нарушение = гиперинфляция или поломка баланса на продакшне.

| Механика | Лимит / Формула (из кода) |
|----------|---------------------------|
| Trash Lootbox (`150 ₪`) | RTP ≤ 85% (target ~52.8%, Nominal ≤ 55%, Cash ~17%), 50% burn в `abu_yacht_fund` |
| Gold Safe (`500 ₪`) | RTP ≤ 85% (target ~62.1%, Nominal ≤ 65%, Cash ~23%), 50% burn в `abu_yacht_fund` |
| Whale Safe (`P(n) = int(50000 * 1.5^n)`) | Nominal RTP ≤ 65%, Liquid Cash RTP ≤ 20%, **70% burn** в `abu_yacht_fund` |
| Duplicate cashback | `min(int(case_price * 0.30), int(item_price * 0.20))` (weapon whale cap `<= 15000`) |
| Scrap recycling | `SCRAP_TAX_RATE = 0.40`, `MAX_SCRAP_RECOVERY_RATE = 0.60`; Pity = `10` (`LOOTBOX_PITY_THRESHOLD`) |
| Auctions (`finish_active_auctions`) | Атомарный escrow (`Auctions`, `AuctionBids`), мгновенный refund, anti-sniping (`+300s`), **100% burn** победной ставки |
| Wealth Tax (`process_daily_wealth_tax`) | Прогрессивные тиры (`<=50k`, `<=500k`, `<=5M`, `>5M`), `1.5x` idle surcharge (`>500k` & `>=72h`), **100% burn** |
| Class Wars (`/raid_oligarch`) | **70% burn** в `abu_yacht_fund`, **30%** делится поровну между 5 пролетариями |
| Wardrobe `/rob` deflect | `min(cap, max(0.0, round(tot_def * 0.005, 4)))` (`cap = 0.85` с сетом, `0.75` без; `hat_golden_foil >= 0.25`, `body_padishah_mantle >= 0.50`), `rob_stolen_reduction_pct = min(0.60, tot_def / 200.0)` |
| Wardrobe evasion / mute / debuff | `evasion`: `0.40` (`feet_golden_sneakers`), `0.30` (`feet_sneakers`); `mute_reduction_pct`: `70` (`set_riot_police`), `50` (`hat_helmet`); `debuff_reduction_pct`: `min(0.60, max(0, tot_san) * 0.006)` |

**Запрещено** изменять дроп-таблицы (`TRASH_ITEMS`, `PREMIUM_JUNK`, `TRASH_PITY_WARDROBE_POOL`, `GOLD_PITY_WARDROBE_POOL`) или формулы без пересчёта EV и прогона Monte-Carlo (N ≥ 5000) через `tests/test_lootbox_rebalance.py` и `tests/test_whale_money_sinks.py`.

---

## 7. ТЕСТ-ИНФРАСТРУКТУРА И СТАТИЧЕСКИЕ СТОРОЖА

**Тест-сьют — 438 файлов `test_*.py` в `tests/`.** Изолирован от продакшн-DB.

### Правила тестирования:
1. **Изолированная DB:** Все тесты используют `isolated_test_db` из `tests/conftest.py`. Попытка открыть `dvach_bot.db` или любую из 14 БД в `FORBIDDEN_DB_NAMES` (и любые `*.db` в корне) через `sqlite3.connect` / `aiosqlite.connect` → немедленный `RuntimeError`.
2. **Targeted runs:** Не гонять весь 438-файловый сьют на локальную правку (`pyproject.toml`: `asyncio_mode = "strict"`, `-p no:aiohttp -p no:hypothesispytest -p no:twisted`):
   ```powershell
   .\venv\Scripts\python.exe -m pytest tests/test_wardrobe_combat_utility.py -v --timeout=10
   .\venv\Scripts\python.exe -m pytest tests/test_lootbox_rebalance.py -v --timeout=10
   .\venv\Scripts\python.exe -m pytest tests/test_whale_money_sinks.py -v --timeout=10
   ```
3. **Встроенные статические сторожа (`tools/` & `verification_scripts/`):**
   ```powershell
   .\venv\Scripts\python.exe tools\selfcheck.py --fast
   .\venv\Scripts\python.exe tools\smoketest.py
   ```
   `selfcheck.py` ловит дубликаты хэндлеров/функций (`dup`, `handlers`), проблемы с локами (`locks`), несовпадение сигнатур (`arity`), ошибки схемы SQL (`sql`), лимиты `IN` (`invars`), потерянные ключи словарей (`dictkeys`), неочищаемые таблицы (`growth`).
4. **Таймауты:** Дефолт в `pyproject.toml` `timeout = 180`; для юнитов задавать `--timeout=10`, для сьюта `<= 60s`. На Windows в `conftest.py` принудительно включён `WindowsSelectorEventLoopPolicy`.
5. **Telegram API мокирован** на уровне сокетов/HTTP-клиентов (`aiogram.BaseSession.make_request`, `aiohttp`, `requests`, `httpx`, `urllib.request`) — 0 реальных запросов к `api.telegram.org`.
6. **Monte-Carlo & WAL concurrency:** `N >= 5000` итераций для RTP-тестов (`test_lootbox_rebalance.py`, `test_whale_money_sinks.py`) с проверкой deadlock-safety параллельных транзакций.

---

## 8. SECURITY

1. **Секреты только в `.env` / `.envgoogle` / `.envgroq` / `.envagentrouter`.** `BOT_TOKEN`, `GOOGLE_API_KEYS`, `GROQ_API_KEYS`, `AGENTROUTER_API_KEYS`, `ADMINS` — только env. В коде — никогда.
2. **`ADMIN_IDS`** берётся из `common/config.py` → `os.getenv("ADMINS")` (`site_tgach/admin_config.py` импортирует оттуда). Хардкодить `user_id` где-либо ещё — запрещено.
3. **SQL injection:** Только параметризованные запросы (`?` placeholders). Конкатенация SQL-строк — запрещена.
4. **`site_tgach/security.py`:** PoW (`get_pow_challenge_data`, `verify_pow`), IP-бан (`IP_BAN_LIST`), `WHITELISTED_WELL_KNOWN` (RFC paths и легитимные краулеры не должны попадать в bot traps!), `verify_telegram_webapp_data()`.
5. **SSRF-защита (`is_safe_url()`):** В `site_tgach/` валидация схемы (`http`/`https`), портов (`80/443/8080/8443`), `DISALLOWED_HOSTNAMES` (`localhost`, `169.254.169.254`, `169.254.170.2`), приватных/link-local IP и IPv4-mapped IPv6, `ALLOWED_IMPORT_DOMAINS`.
6. **Media processing:** `prepare_image_for_groq` ставит `Image.MAX_IMAGE_PIXELS = 16_000_000` (защита от decompression bomb вроде `50000×50000px`).
7. **`common/secret_redaction.py`:** Использовать `install_logging_redaction()` и `secret_fingerprint()` для очистки токенов из логов.
8. **`SECURITY.md`** в корне — читай перед правками auth/admin/import/media-логики.

---

## 9. SITE_TGACH СПЕЦИФИКА

**`site_tgach/` — полностью отдельный веб-домен.** Не импортировать напрямую хэндлеры/Dispatcher/UI бот-ядра и наоборот (общее — строго через `common/`).

### Ключевые компоненты:
- **`site_tgach/importer.py` (`1,382`L)** — импорт постов с внешних борд (`ALLOWED_IMPORT_DOMAINS`).
- **`site_tgach/tagging_worker.py` (`1,705`L)** — фоновый worker (`BATCH_SIZE = 1`, `TERMINAL_TAGS`). Делегирует визуальный анализ в `site_tgach/vision.py:describe_image` и глубокую проверку безопасности в `site_tgach/neuro_moderator.py:run_deep_check`.
- **`site_tgach/vision.py` (`894`L)** — vision cascade с multi-model fallback, NSFW pre-filter (`detect_high_skin_ratio`, `is_nsfw_text`), 640px ресайз для Groq.
- **`site_tgach/neuro_moderator.py` (`658`L)** — `DEEP_CHECK_PROMPT` + `TAGGING_PROMPT`, авто-цензура (`blur`/`shadow`), `extreme_defense_engine`.
- **`site_tgach/neuro_poster.py` (`716`L)** — автопостинг с LLM (`qwen/qwen3.8-27b` + Gemini fallback).
- **`site_tgach/mirror_worker.py` (`650`L)** и **`site_tgach/mtproto_client.py` (`358`L)** — CDN-зеркала (`catbox`, `freeimage`, `pixhost`, `imgbb`, `zeroxzero`) и MTProto (`pyrogram==2.0.106`).

### Правила `site_tgach`:
1. **`TAGGING_PROMPT` и `DEEP_CHECK_PROMPT`** в `neuro_moderator.py`, а `describe_image` prompt — в `vision.py`. Не плодить дублирующие промпты.
2. **Groq text-only vs vision:** Если модель не мультимодальная, не слать туда `image_url` (в `neuro_moderator.py` `has_images=True` намеренно байпасит text-only Groq в Gemini Vision).
3. **CDN-хосты (`catbox`, `freeimage`, `pixhost`, `imgbb`, `zeroxzero`)** — у каждого своя логика retry, таймаутов и пауз (см. защиту от loop-паузы Catbox 412).
4. **`GeoLite2-Country.mmdb`** (`site_tgach/`) — бинарная база (9.6 MB). Не трогать, не заменять без обновления с MaxMind.
5. **`hf_batcher.py`** — HuggingFace inference/dataset batching (`BATCH_SIZE = 77`). Не блокировать event loop и всегда использовать `proxy_env` контекст-менеджер.
6. **`SITE_DB_MAINTENANCE_ENABLED`** — при запуске сайта рядом с ботом тяжёлое обслуживание БД остаётся за ботом.

---

## 10. ЗАПРЕЩЕНО В ЭТОМ ПРОЕКТЕ

- ❌ Удалять/деактивировать LLM-модели по `429` ошибке — это rate limit, не смерть модели
- ❌ Тестировать API-ключи параллельными запросами без пауз — бан аккаунта
- ❌ Класть scratch-скрипты в корень `dvachbot` — только `<appDataDir>/brain/<id>/scratch/`
- ❌ `git add .` без diff-аудита
- ❌ Синхронные blocking calls в async-хэндлерах (`time.sleep`, `requests.get`)
- ❌ Изменять дроп-таблицы или формулы экономики без Monte-Carlo верификации RTP
- ❌ Хардкодить `user_id` администраторов вне `common/config.py` / `.env`
- ❌ Писать напрямую в `dvach_bot.db` из скриптов-разведчиков или тестов
- ❌ Смешивать `site_tgach/` и бот-ядро (`main.py`/`handlers/`/`ai_manager.py`) напрямую — только через `common/`
- ❌ Убирать `_get_persona_semaphore()` (`1`) или `_get_deep_check_semaphore()` (`2`) без понимания 429-последствий
- ❌ Ставить `httponly=True` на куку `user_country`
- ❌ Править `main.src.js` / `style.src.css` без обновления `main.js`/`main.min.js`/`.gz` и `style.css`/`style.min.css`/`.gz`
- ❌ Запускать весь тест-сьют (438 файлов) для верификации одного локального изменения
