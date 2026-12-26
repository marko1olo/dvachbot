---
paths:
  - "common/database.py"
  - "common/db_pool.py"
  - "tests/conftest.py"
---

# dvachbot database layer (`aiosqlite` WAL)

Canonical law is `AGENTS.md` §3 and `GEMINI.md` §8–§9; full schema reference is `.agents/DATABASE.md`.

- Production database is `dvach_bot.db` in SQLite WAL mode (`common/database.py` is `11,833` lines / `~542 KB` — locate target functions via `rg`/`agy-fast`, read full function/block before editing).
- All multi-table mutations (balance + inventory + audit log, auction escrow/refund) MUST execute inside `db_transaction` (`BEGIN IMMEDIATE` or nested `SAVEPOINT`, shielded `COMMIT`/`ROLLBACK`) with `db_lock` (`LazyLock`, `WATCHDOG_TIMEOUT_SEC = 35.0`, `.prioritized()`) from `common/db_pool.py`. Never hold `db_lock` across long external HTTP awaits; use `db_sleep()` when sleeping inside a lock.
- Never use `EXCLUSIVE` locks without necessity; WAL supports concurrent reads with serialized writes via `db_lock`.
- Parameterized `?` placeholders only — zero string concatenation in SQL. Chunk `IN (?, ...)` clauses above 500 parameters (SQLite `SQLITE_LIMIT_VARIABLE_NUMBER = 32766`).
- Schema migrations belong strictly inside `initialize_database()`. Verify hot queries (`user_id`, `created_at`, `chat_id`) with `EXPLAIN QUERY PLAN` and `.\venv\Scripts\python.exe tools\selfcheck.py sql growth invars`.
- Tests MUST use `isolated_test_db` from `tests/conftest.py` (never touch `dvach_bot.db` or any DB in the 14 `FORBIDDEN_DB_NAMES` or `*.db` in root — direct access raises `RuntimeError`).
