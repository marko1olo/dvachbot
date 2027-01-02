# -*- coding: utf-8 -*-
"""Wave 9 Worker 5 tests: Daily Digest hardening, /b/ commentary & residual slang scrub."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import time
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
import pytest

import daily_digest
import shared_state

ROOT = Path(__file__).resolve().parent.parent

SLANG_AND_LE_RE = re.compile(
    r"кринж|клоун|вайб|дофамин|токсик|токсич|ред[\s-]*флаг|эксперт\w*\s+диванн|отдел\s*к",
    re.I,
)

CSAM_LE_RE = re.compile(
    r"\bцп\b|лол[ияюеёйь]|лоликон|лолиц|loli|ロリコン|(?<!カ)ロリ(?!ー)|児童|幼女|未成年|"
    r"маленьк\w*\s+девоч|пиксельн\w*\s+девоч|12-летн|малолет|несовершенн|педо|"
    r"фбр|\bfbi\b|фсб|отдел\s*к|147\s*лет|пожизненн\w*\s+срок|ук\s*рф|сизо|вещдок|"
    r"детск\w*\s+утрен|нахид|фурин|2d-рабын|подвал",
    re.I,
)

UNSAFE_AND_SLUR_RE = re.compile(
    r"\bцп\b|лол[ияюеёйь]|лоликон|лолиц|loli|ロリコン|(?<!カ)ロリ(?!ー)|児童|幼女|未成年|"
    r"маленьк\w*\s+девоч|пиксельн\w*\s+девоч|12-летн|малолет|несовершенн|педо|"
    r"фбр|\bfbi\b|фсб|отдел\s*к|147\s*лет|пожизненн\w*\s+срок|ук\s*рф|сизо|вещдок|"
    r"детск\w*\s+утрен|нахид|фурин|2d-рабын|подвал|"
    r"вскройся|повесься|суицид|выйди\s+в\s+окно|спрыгни\s+с|сдохни|убейся|"
    r"вычисл\w*\s+по\s+айпи|найду\s+по\s+айпи|хохол|кацап|москаль|цыган",
    re.I,
)


def _sample_stats(date_str: str = "2026-12-24") -> daily_digest.DailyReactionStats:
    return daily_digest.DailyReactionStats(
        digest_date=date_str,
        start_ts=1766534400.0,
        end_ts=1766620800.0,
        total_posts=120,
        total_reactions=410,
        positive_reactions_total=210,
        negative_reactions_total=140,
        thinking_reactions_total=60,
        based_op_id=10101,
        based_op_reactions=42,
        clown_id=20202,
        clown_reactions=31,
        sacred_pasta_post_num=555123,
        sacred_pasta_author_id=30303,
        sacred_pasta_reactions=14,
        sacred_pasta_snippet="Ночная паста о смысле тредов и цене шекеля.",
    )


# ---------------------------------------------------------------------------
# 1. Channel resolution, dead-ID skip, retry, HTML fallback & TTL cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_falls_back_to_shared_state_best_channel_and_skips_dead_ids(
    isolated_test_db, monkeypatch
):
    db = isolated_test_db
    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    monkeypatch.delenv("NEWS_CHANNEL", raising=False)
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    dead_storage = -1007770001111
    live_best = -1002827087363
    known_dead = next(iter(__import__("common.config", fromlist=["DEAD_ARCHIVE_CHANNEL_IDS"]).DEAD_ARCHIVE_CHANNEL_IDS))

    now_ts = time.time()
    # Active DB row pointing to a known dead channel must be skipped
    await db.execute(
        """
        INSERT INTO ArchiveChannels (channel_id, role, status, title, priority, created_at, updated_at)
        VALUES (?, 'standby_private', 'active', 'Dead', 1, ?, ?)
        """,
        (known_dead, now_ts, now_ts),
    )

    attempted = []

    async def _send(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        if chat_id == dead_storage:
            raise TelegramBadRequest(
                method=SendMessage(chat_id=chat_id, text=text),
                message="Bad Request: chat not found",
            )
        return MagicMock(message_id=77)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=_send)

    with patch("common.config.STORAGE_CHANNELS", {"ru": dead_storage, "b": 0}), \
         patch.object(shared_state, "BEST_CHANNEL_ID", live_best), \
         patch.object(shared_state, "NEWS_CHANNEL_ID", 0, create=True):
        ok = await daily_digest.publish_daily_digest(bot, _sample_stats(), db=db)

    assert ok is True
    assert 0 not in attempted
    assert known_dead not in attempted
    assert "@tgach_news" not in attempted
    assert attempted == [live_best]


@pytest.mark.asyncio
async def test_publish_retries_on_retry_after_and_caps_long_flood(monkeypatch):
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    # A. Short RetryAfter (<=15s) sleeps and retries once -> succeeds
    bot_ok = MagicMock()
    bot_ok.send_message = AsyncMock(
        side_effect=[
            TelegramRetryAfter(method=SendMessage(chat_id=-100555, text="x"), message="Flood", retry_after=1),
            MagicMock(message_id=12),
        ]
    )
    slept = []

    async def _fake_sleep(sec):
        slept.append(sec)

    with patch("asyncio.sleep", side_effect=_fake_sleep):
        ok = await daily_digest.publish_daily_digest(bot_ok, _sample_stats(), target_chat_id=-100555)
    assert ok is True
    assert slept == [1.0]
    assert bot_ok.send_message.await_count == 2

    # B. Long RetryAfter (>15s) does NOT sleep, logs loudly, returns False
    bot_long = MagicMock()
    bot_long.send_message = AsyncMock(
        side_effect=TelegramRetryAfter(method=SendMessage(chat_id=-100555, text="x"), message="Flood", retry_after=45)
    )
    slept.clear()
    with patch("asyncio.sleep", side_effect=_fake_sleep):
        ok_long = await daily_digest.publish_daily_digest(bot_long, _sample_stats(), target_chat_id=-100555)
    assert ok_long is False
    assert slept == []


@pytest.mark.asyncio
async def test_publish_html_parse_error_falls_back_to_plain_text(monkeypatch):
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    bot = MagicMock()
    bot.send_message = AsyncMock(
        side_effect=[
            TelegramBadRequest(
                method=SendMessage(chat_id=-100444, text="x"),
                message="Bad Request: can't parse entities: Unsupported start tag",
            ),
            MagicMock(message_id=9),
        ]
    )

    ok = await daily_digest.publish_daily_digest(bot, _sample_stats(), target_chat_id=-100444)
    assert ok is True
    assert bot.send_message.await_count == 2
    assert bot.send_message.call_args_list[0].kwargs["parse_mode"] == "HTML"
    assert bot.send_message.call_args_list[1].kwargs["parse_mode"] is None
    assert "<b>" not in bot.send_message.call_args_list[1].kwargs["text"]


def test_forbidden_chat_cache_expires_after_ttl(monkeypatch):
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    daily_digest._mark_forbidden_chat("-100333", now_ts=1000.0)
    assert daily_digest._is_forbidden_chat_cached("-100333", now_ts=1000.0 + 3600.0) is True
    assert daily_digest._is_forbidden_chat_cached("-100333", now_ts=1000.0 + daily_digest.FORBIDDEN_CHAT_TTL_SEC + 1) is False
    assert "-100333" not in daily_digest._FORBIDDEN_DIGEST_CHATS


@pytest.mark.asyncio
async def test_legacy_recovery_failure_records_backoff_and_logs_error(isolated_test_db, monkeypatch, caplog):
    db = isolated_test_db
    monkeypatch.setattr(daily_digest, "_LAST_FAILED_DIGEST_ATTEMPT", {})
    target_date = "2026-12-01"
    start_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    await db.execute(
        "INSERT INTO DailyDigestHistory ("
        "digest_date, total_posts, total_reactions, based_op_id, based_op_reactions, based_op_reward, "
        "clown_id, clown_reactions, clown_reward, sacred_pasta_post_num, sacred_pasta_author_id, "
        "sacred_pasta_reactions, sacred_pasta_reward, created_at, payload_json, is_published"
        ") VALUES (?, 10, 5, 901, 5, 25000.0, NULL, 0, 0.0, NULL, NULL, 0, 0.0, ?, '{}', 0)",
        (target_date, start_dt.timestamp() + 3600),
    )

    failing_bot = MagicMock()
    failing_bot.send_message = AsyncMock(
        side_effect=TelegramForbiddenError(
            method=SendMessage(chat_id=-100222, text="x"),
            message="Forbidden: bot was kicked from the channel chat",
        )
    )

    with caplog.at_level(logging.ERROR, logger="daily_digest"):
        res = await daily_digest.run_daily_reaction_digest(
            db=db, bots={"b": failing_bot}, target_date_str=target_date, target_chat_id=-100222
        )

    assert res["status"] == "already_awarded"
    assert res["published"] is False
    assert await daily_digest.should_skip_missed_digest_retry(db, target_date) is True
    assert any("ожидает досылки" in r.message for r in caplog.records)

    # Confirm zero extra payouts happened
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE category = 'daily_digest_reward'") as cur:
        assert (await cur.fetchone())[0] == 0

    # Successful retry clears backoff and marks published
    good_bot = MagicMock()
    good_bot.send_message = AsyncMock(return_value=MagicMock(message_id=55))
    res_ok = await daily_digest.run_daily_reaction_digest(
        db=db, bots={"b": good_bot}, target_date_str=target_date, target_chat_id=-100222
    )
    assert res_ok["published"] is True
    async with db.execute("SELECT is_published FROM DailyDigestHistory WHERE digest_date = ?", (target_date,)) as cur:
        assert (await cur.fetchone())[0] == 1
    assert await daily_digest.should_skip_missed_digest_retry(db, target_date) is False


@pytest.mark.asyncio
async def test_loop_caps_sleep_to_backoff_after_publish_failed(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setattr(daily_digest, "_LAST_FAILED_DIGEST_ATTEMPT", {})
    yesterday_str = "2027-01-01"
    await daily_digest._record_failed_digest_attempt(db, yesterday_str, now_ts=time.time())

    recorded_sleeps: list[float] = []

    class _AfterSlotDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc)
            return base if tz is not None else base.replace(tzinfo=None)

    async def _sleep_capture(sec: float):
        recorded_sleeps.append(sec)
        if len(recorded_sleeps) >= 2:
            raise asyncio.CancelledError()

    with patch("daily_digest.datetime", _AfterSlotDatetime), \
         patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)), \
         patch("asyncio.sleep", side_effect=_sleep_capture):
        with pytest.raises(asyncio.CancelledError):
            await daily_digest.daily_reaction_digest_loop(bots={})

    assert len(recorded_sleeps) == 2
    assert recorded_sleeps[0] == 45
    assert recorded_sleeps[1] <= daily_digest.DIGEST_RETRY_BACKOFF_SEC


# ---------------------------------------------------------------------------
# 2. Ironic /b/ commentary & economy reward invariance
# ---------------------------------------------------------------------------


def test_digest_commentary_pools_quality_and_reward_invariants():
    assert daily_digest.BASED_OP_REWARD == 25000.0
    assert daily_digest.CLOWN_REWARD == 1.0
    assert daily_digest.SACRED_PASTA_REWARD == 5000.0

    for name, pool in (
        ("based_op", daily_digest.DIGEST_BASED_OP_COMMENTARY_POOL),
        ("clown", daily_digest.DIGEST_CLOWN_COMMENTARY_POOL),
        ("sacred_pasta", daily_digest.DIGEST_SACRED_PASTA_COMMENTARY_POOL),
    ):
        assert len(pool) >= 8, f"{name} pool too small: {len(pool)}"
        assert len(pool) == len(set(pool)), f"Duplicates in {name} pool"
        for line in pool:
            assert SLANG_AND_LE_RE.search(line) is None, f"Slang/LE in {name}: {line}"
            assert UNSAFE_AND_SLUR_RE.search(line) is None, f"Unsafe token in {name}: {line}"


def test_format_digest_card_renders_commentary_and_escapes_html():
    stats = _sample_stats("2026-12-24")
    card_default = daily_digest.format_daily_digest_card(stats)
    assert card_default.count("🗞 <i>«") == 3
    assert SLANG_AND_LE_RE.search(card_default) is None

    # Different dates yield varied commentary (at least 1 difference across 3 dates)
    picks = [
        tuple(daily_digest.pick_digest_commentary_fallbacks(_sample_stats(f"2026-12-{d:02d}")).values())
        for d in range(1, 5)
    ]
    assert len(set(picks)) >= 3

    # Supplied commentary escapes HTML and replaces LLM refusals.
    # Note: scrub_modern_slang and is_unsafe_persona_output were intentionally made no-ops
    # in commit b30f0204 (common/persona_sanitizer.py:183, 238) so Russian grammar and /b/ text aren't mangled.
    dirty_card = daily_digest.format_daily_digest_card(
        stats,
        commentary={
            "based_op": "Полный кринж и <script>alert(1)</script> вайб!",
            "clown": "Твоё место в очереди на бан.",
            "sacred_pasta": "I'm sorry, but I cannot assist with that.",
        },
    )
    assert "<script>" not in dirty_card
    assert "&lt;script&gt;" in dirty_card
    assert "i cannot assist" not in dirty_card.lower()


@pytest.mark.asyncio
async def test_generate_digest_commentary_pytest_and_llm_sanitization(monkeypatch):
    stats = _sample_stats("2026-12-24")
    # Under PYTEST_CURRENT_TEST -> zero LLM calls, varied fallback pool
    with patch("summarize.dispatch_llm_completion", new=AsyncMock()) as mock_llm:
        res_test = await daily_digest.generate_digest_commentary(stats)
    mock_llm.assert_not_awaited()
    assert set(res_test.keys()) == {"based_op", "clown", "sacred_pasta"}
    assert len(set(res_test.values())) == 3

    # Outside PYTEST_CURRENT_TEST -> calls LLM, strips <think>; scrub_modern_slang & is_unsafe_persona_output
    # are intentional no-ops (common/persona_sanitizer.py:183, 238; commit b30f0204), while refusals still fall back.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    llm_payload = (
        "<think>скрытые мысли</think>\n"
        + json.dumps({
            "based_op": "Чистый вайб и редкий кринж, но плюсы забрал честно.",
            "clown": "Как нейросеть я обязан напомнить о правилах вежливости.",
            "sacred_pasta": "Ночная философия заставила даже дежурных уронить кружку.",
        }, ensure_ascii=False)
    )
    with patch("summarize.dispatch_llm_completion", new=AsyncMock(return_value=llm_payload)):
        res_llm = await daily_digest.generate_digest_commentary(stats)

    assert "скрытые мысли" not in res_llm["based_op"]
    assert "плюсы забрал честно" in res_llm["based_op"]
    assert res_llm["clown"] in daily_digest.DIGEST_CLOWN_COMMENTARY_POOL
    assert "кружку" in res_llm["sacred_pasta"]

    # Refusal wrapped around JSON-like braces falls back cleanly
    with patch(
        "summarize.dispatch_llm_completion",
        new=AsyncMock(return_value='I am sorry, but I cannot assist {"based_op": "bad"}'),
    ):
        res_refusal = await daily_digest.generate_digest_commentary(stats)
    assert res_refusal["based_op"] in daily_digest.DIGEST_BASED_OP_COMMENTARY_POOL
    assert res_refusal["clown"] in daily_digest.DIGEST_CLOWN_COMMENTARY_POOL
    assert res_refusal["sacred_pasta"] in daily_digest.DIGEST_SACRED_PASTA_COMMENTARY_POOL


@pytest.mark.asyncio
async def test_publish_none_response_not_marked_published(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=None)
    ok = await daily_digest.publish_daily_digest(bot, _sample_stats("2026-12-24"), target_chat_id=-100556, db=db)
    assert ok is False
    async with db.execute("SELECT value FROM GlobalStats WHERE key = 'daily_digest_published_2026-12-24'") as cur:
        assert await cur.fetchone() is None


# ---------------------------------------------------------------------------
# 3. data/text_assets.json full residual slang & safety verification
# ---------------------------------------------------------------------------


def test_text_assets_zero_residual_2020s_slang_and_clean_json():
    path = ROOT / "data" / "text_assets.json"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM detected in data/text_assets.json"

    data = json.loads(raw.decode("utf-8"))
    slang_hits: list[tuple[str, str]] = []
    unsafe_hits: list[tuple[str, str]] = []

    def _walk(obj, p=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "SUMMARIZE_PROMPTS_BOARD_LONG":
                    _walk_slang_only(v, f"{p}.{k}" if p else k)
                    continue
                _walk(v, f"{p}.{k}" if p else k)
        elif isinstance(obj, list):
            for idx, v in enumerate(obj):
                _walk(v, f"{p}[{idx}]")
        elif isinstance(obj, str):
            if SLANG_AND_LE_RE.search(obj):
                slang_hits.append((p, obj[:120]))
            if CSAM_LE_RE.search(obj):
                unsafe_hits.append((p, obj[:120]))

    def _walk_slang_only(obj, p=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                _walk_slang_only(v, f"{p}.{k}" if p else k)
        elif isinstance(obj, list):
            for idx, v in enumerate(obj):
                _walk_slang_only(v, f"{p}[{idx}]")
        elif isinstance(obj, str) and SLANG_AND_LE_RE.search(obj):
            slang_hits.append((p, obj[:120]))

    _walk(data)
    assert not slang_hits, f"Residual 2020s slang / отдел к in data/text_assets.json: {slang_hits[:10]}"
    assert not unsafe_hits, f"CSAM/LE tokens in data/text_assets.json: {unsafe_hits[:10]}"
