---
paths:
  - "main.py"
  - "ai_manager.py"
  - "summarize.py"
  - "shared_state.py"
  - "bot_watchdog.py"
---

# dvachbot God Modules — surgical edits only

Canonical law is `AGENTS.md` and `GEMINI.md`.

- `main.py` (`34,940`L, `~1.9 MB`) holds Telegram `aiogram 3.x` (`>=3.10.0,<3.23.0`) `Dispatcher`, middlewares, routers (`_fallback_router` MUST sit after command routers and before `message_router`), healthcheck server (`:8080`), and `bot.lock`. `ai_manager.py` (`6,155`L, `~480 KB`) orchestrates bot persona replies/roasts. `summarize.py` (`1,562`L, `~76 KB`) holds the multi-provider LLM cascade (AgentRouter `gpt-6.2-sol` + Google Gemini + Groq + OpenRouter/OpenAI + extractive fallback). Locate exact target regions with `rg` / `agy-fast` `batch_search` / `quick_outline` and read the full block before editing.
- `shared_state.py`: every mutation of shared async state (`BoundedDict`, `BoundedDefaultDict`, `message_queues`) MUST hold `asyncio.Lock` / `LazyLock`.
- `summarize.py`: preserve `_get_persona_semaphore()` (`asyncio.Semaphore(1)` — protects against HTTP 429 bursts), `_SUMMARY_CACHE`, `_IN_FLIGHT_REQUESTS`, and reuse `get_shared_http_client()` instead of creating per-call `httpx.AsyncClient` instances.
- `bot_watchdog.py`: never leave a 0-byte `bot.restart` file; respect `bot.stop` controlled drain (`BOT_STOP_WAIT_SEC=930`) and `logs/bot_heartbeat.json` (`45s`).
- Zero blocking I/O in `async def` handlers (`time.sleep`, sync `requests`). Use `asyncio.sleep`, `aiohttp`, `httpx.AsyncClient`, and `spawn_task()` (`common/task_manager.py`).
- Run targeted checks after edits: `.\venv\Scripts\python.exe -m py_compile`, `ruff check`, `mypy`, `.\venv\Scripts\python.exe tools\selfcheck.py --fast`, and `.\venv\Scripts\python.exe -m pytest tests/test_main.py tests/test_summarize.py -v`.
