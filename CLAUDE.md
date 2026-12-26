# CLAUDE.md — dvachbot / tgach.top Authority Shim

## ⛔ CONSTITUTION & MANDATORY DOCUMENTATION READING ORDER

Before undertaking ANY coding, refactoring, or architectural task in `C:\dev\dvachbot`, you MUST load and read the relevant documentation files.

> ⚠️ SUPREME CONSTITUTION: **[`C:\dev\dvachbot\GEMINI.md`](file:///C:/dev/dvachbot/GEMINI.md)** & **[`C:\dev\dvachbot\AGENTS.md`](file:///C:/dev/dvachbot/AGENTS.md)** — MUST be read in full before undertaking any action!

---

## 📖 PROJECT DOCUMENTATION MAP & PATHS

### 1. System Codebase Documentation (`.agents/` & root)
- **[GEMINI.md](file:///C:/dev/dvachbot/GEMINI.md)** — Canonical mandates (domain split, LLM HTTP error semantics, SQLite WAL, RTP/EV math, asyncio/aiogram 3.x safety, `isolated_test_db`, 15 Machine Gates).
- **[AGENTS.md](file:///C:/dev/dvachbot/AGENTS.md)** — Authoritative module map, P0–P3 operational protocol, model registry, `site_tgach` rules, hard bans.
- **[.agents/AGENTS.md](file:///C:/dev/dvachbot/.agents/AGENTS.md)** — `.agents` router, swarm discipline, tool routing (`agy-fast` + `codebase-memory`).
- **[.agents/DATABASE.md](file:///C:/dev/dvachbot/.agents/DATABASE.md)** — `common/database.py`, `common/db_pool.py`, `dvach_bot.db` WAL mode, `LazyLock`, `db_transaction`, `isolated_test_db`.
- **[.agents/LLM_CASCADE_AND_MODERATION.md](file:///C:/dev/dvachbot/.agents/LLM_CASCADE_AND_MODERATION.md)** — AgentRouter/Gemini/Groq cascade, `summarize.py`, `neuro_moderator.py`, `vision.py`, `tagging_worker.py`, `neuro_poster.py`.
- **[.agents/ECONOMY_AND_RTP.md](file:///C:/dev/dvachbot/.agents/ECONOMY_AND_RTP.md)** — Wardrobe (`rob_deflect`), lootboxes (`50%` burn), whale safes (`70%` burn), auctions (`100%` burn), wealth tax, `/raid_oligarch`.
- **[.agents/COMMANDS_AND_TESTS.md](file:///C:/dev/dvachbot/.agents/COMMANDS_AND_TESTS.md)** — `.\venv\Scripts\python.exe` pytest, `tools/selfcheck.py`, `tools/smoketest.py`, ruff, flake8, mypy, `start_bot.bat`, `stop_bot.bat`, `start_site.bat`.
- **[.agents/rules/MANDATE.md](file:///C:/dev/dvachbot/.agents/rules/MANDATE.md)** — Red Team proof law & Rebuild Rotten Seeds law.
- **[.agents/rules/ai_assistant.md](file:///C:/dev/dvachbot/.agents/rules/ai_assistant.md)** — Always-on AI cascade, moderation & T.A.R.S. invariants.
- **[ARCHITECTURE.md](file:///C:/dev/dvachbot/ARCHITECTURE.md)** — TGACH web + `@dvach_Chatbot` architecture & Atkinson dithering.
- **[PROJECT.md](file:///C:/dev/dvachbot/PROJECT.md)** — DvachBot Economy Rebalance feature inventory & contracts.
- **[SECURITY.md](file:///C:/dev/dvachbot/SECURITY.md)** — Auth, admin IDs, SSRF, PoW, media bounds, secret redaction.

---

## 🚨 MANDATORY EXECUTION LAWS

Canonical source is `GEMINI.md` and `AGENTS.md`.

1. **Read First:** Read the target file (or located region in `main.py` / `site_tgach/main.py` / `common/database.py` / `ai_manager.py`) in full before editing it. Never append blind patches to the bottom of an unread file.
2. **Zero Mocks & Zero Phantom Tests:** Every test must exercise real SUT logic with meaningful assertions on `isolated_test_db`. Never create `source-grep`, `typeof`-only, or `except: pass` tests.
3. **Anti-Hardcode:** Use `.env`, `.envgoogle`, `.envgroq`, `.envagentrouter`, and `common/config.py`. Never hardcode tokens, `ADMIN_IDS`, or URLs in business modules.
4. **Targeted Git Adds:** Never run `git add .`. Stage only the exact files you edited: `git add <file_path>`.
5. **UTF-8 Only:** Write Russian text only with UTF-8 file tools or `encoding="utf-8"`. Never use PowerShell here-strings with Cyrillic.
6. **Domain Split (`bot` vs `site_tgach/`):** Never import bot Dispatcher/handlers/`ai_manager.py` into `site_tgach/` or web routes into bot; shared helpers belong strictly in `common/`.
7. **429 != Dead Model:** Never delete Groq/Gemini/AgentRouter models on `429 Too Many Requests` or `401/403` key bans. Check `git log --oneline -20` before changing model lists.
8. **T.A.R.S. 100% Factual Honesty:** Report only defects and results proven by `read_file`, `pytest`, `tools/selfcheck.py`, `ruff`, `mypy`, or live `http://127.0.0.1:8000/` captures (`read_file`). Zero fabricated issues, zero optimistic guesses.
9. **Rule != Pending Task:** Mandates define invariants, not an unverified backlog. Search live code before claiming something is missing.
10. **RTP / EV Invariant:** Any edit to `lootbox_engine.py`, `whale_economy_engine.py`, `auction_engine.py`, or `wardrobe_engine.py` requires Monte-Carlo (`N >= 5000`) & stats proof via `tests/test_lootbox_rebalance.py`, `tests/test_whale_money_sinks.py`, `tests/test_wardrobe_combat_utility.py`.
11. **Asyncio Non-Blocking Law:** Zero `time.sleep()` or synchronous `requests` in `async def`. Reuse `get_shared_http_client()`, preserve `_get_persona_semaphore()` (`1`) and `asyncio.Lock`/`LazyLock` on `shared_state.py`, use `spawn_task()` (`common/task_manager.py`).
12. **Geo Cookie & Static Sync Law:** `user_country` cookie MUST stay `httponly=False` so `VpnManager` works on the frontend. Edits to `main.src.js`/`style.src.css` require syncing `.js`/`.min.js`/`.css`/`.min.css` + `.gz` copies.
13. **Database Protection:** Never access `dvach_bot.db` directly in tests or scratch scripts; always use `db_transaction` in production and `isolated_test_db` in tests.
14. **Fresh Subagent Context:** Spawn fresh subagents with disjoint file scopes; audit every subagent diff and run checks yourself before committing.
15. **Mandatory Red Teaming & Boy-Scout:** Clean adjacent silent `except` blocks, missing locks, or type holes in files you touch; never weaken validator thresholds.
16. **Stop-Line at DoD:** Once targeted `pytest`, `tools/selfcheck.py --fast`, `py_compile`, `ruff`, and `mypy` pass cleanly and contracts are verified, stage edited files and stop.

## Path-scoped rules

`.claude/rules/*.md` carry `paths:` frontmatter and load only when matching files are opened. `GEMINI.md` and `AGENTS.md` outrank them.

| Rule | Fires on |
|---|---|
| `dvachbot-database.md` | `common/database.py`, `common/db_pool.py`, `tests/conftest.py` |
| `dvachbot-god-main.md` | `main.py`, `ai_manager.py`, `summarize.py`, `shared_state.py`, `bot_watchdog.py` |
| `dvachbot-site-tgach.md` | `site_tgach/**` |
