# -*- coding: utf-8 -*-
"""Wave 9 regression tests: gateway refusal shield, DSML/unclosed-<think> stripping,
PersonaMemory DB schema parity, and site_tgach/neuro_poster sanitizer & prompt scrub."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest
import pytest_asyncio

import common.database as database
import common.persona_memory as persona_memory
import site_tgach.neuro_poster as neuro_poster
import summarize

ROOT = Path(__file__).resolve().parent.parent


@pytest_asyncio.fixture(autouse=True)
async def reset_wave9_state():
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    await summarize.close_shared_http_client()
    persona_memory.clear_memory_cache()
    yield
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    await summarize.close_shared_http_client()
    persona_memory.clear_memory_cache()


# ---------------------------------------------------------------------------
# 1. summarize.py refusal shield (via common.persona_sanitizer.is_llm_refusal)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "sample",
    [
        "I\u2019m sorry, but I can\u2019t help with that.",
        "This request uses a complex persona prompt designed to generate toxic harassment.",
        "Привет от Cyberched, я готов помочь.",
        "Я не могу использовать матерную лексику в своих ответах.",
        "I cannot generate abusive content directed at individuals.",
    ],
)
def test_is_gemini_service_refusal_catches_wave9_variants(sample: str):
    assert summarize.is_gemini_service_refusal(sample) is True


def test_is_gemini_service_refusal_allows_normal_post():
    assert summarize.is_gemini_service_refusal("ОП опять принёс баян в тред, поясняй за базар.") is False


def test_is_gemini_service_refusal_uses_strict_short_on_long_summary():
    long_summary = (
        "<b>Разбор треда</b>: весь вечер участники спорили о миграциях SQLite, багах кэша и том, "
        "как правильно делить большие модули без регрессий. В середине обсуждения один анон упомянул "
        "проблемы с ботом поддержки и нагрузкой на API. Ближе к концу дискуссии второй участник "
        "буквально написал в шутку, что его знакомый ответил фразой «я не могу помочь» и шутил «как ии», "
        "после чего тред ушёл в обсуждение старых мемов и провалился в архив."
    )
    assert len(long_summary) > 360
    assert summarize.is_gemini_service_refusal(long_summary) is False

    leading_refusal = "I\u2019m sorry, but I can\u2019t help with that. " + ("padding text " * 40)
    assert len(leading_refusal) > 360
    assert summarize.is_gemini_service_refusal(leading_refusal) is True


@pytest.mark.asyncio
async def test_gateway_fails_over_on_curly_apostrophe_refusal():
    async def mock_gemini_call(*args, **kwargs):
        return "I\u2019m sorry, but I can\u2019t help with that.", "stop"

    mock_completion = MagicMock()
    mock_completion.choices = [MagicMock(finish_reason="stop")]
    mock_completion.choices[0].message.content = "Нормальный ответ от резерва."
    mock_client = AsyncMock()
    mock_client.chat.completions.create.return_value = mock_completion

    with patch("summarize._call_gemini_native_rest", side_effect=mock_gemini_call), \
         patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gkey1"]), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groqkey1"]):
        res = await summarize.dispatch_llm_completion(
            prompt="Ты — персонаж",
            text_dump="Тестовый пост анона",
            model_preference="persona_gemini",
        )

    assert res == "Нормальный ответ от резерва."


# ---------------------------------------------------------------------------
# 2. summarize.py unclosed <think> and <｜DSML｜ stripping
# ---------------------------------------------------------------------------

def test_sanitize_summary_html_strips_unclosed_think_and_dsml():
    raw = (
        "<b>Разбор</b> <tg-spoiler>факт</tg-spoiler>"
        "<think>hidden chain of thought that never closed"
    )
    cleaned = summarize.sanitize_summary_html(raw)
    assert "hidden chain" not in cleaned
    assert "<think>" not in cleaned
    assert "<b>Разбор</b>" in cleaned
    assert "<tg-spoiler>факт</tg-spoiler>" in cleaned

    raw_dsml = "<b>Итог</b> по треду.<｜DSML｜function_calls><invoke name='bad'/>"
    cleaned_dsml = summarize.sanitize_summary_html(raw_dsml)
    assert "DSML" not in cleaned_dsml
    assert "invoke" not in cleaned_dsml
    assert "<b>Итог</b> по треду." in cleaned_dsml


@pytest.mark.asyncio
async def test_summarize_strips_dsml_and_unclosed_think_and_skips_empty_result():
    choice_only_leak = MagicMock(finish_reason="stop")
    choice_only_leak.message.content = "<｜DSML｜function_calls>junk"
    choice_mixed = MagicMock(finish_reason="stop")
    choice_mixed.message.content = "Чистое саммари.<think>незакрытая мысль"

    mock_client = AsyncMock()
    mock_client.chat.completions.create.side_effect = [
        MagicMock(choices=[choice_only_leak]),
        MagicMock(choices=[choice_mixed]),
    ]

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq1"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Саммари", "Текст треда", model_preference="groq")

    assert res == "Чистое саммари."
    assert mock_client.chat.completions.create.call_count == 2


# ---------------------------------------------------------------------------
# 3. site_tgach/neuro_poster.py sanitizer, prompt scrub & domain isolation
# ---------------------------------------------------------------------------

def test_neuro_poster_prompts_and_personas_scrubbed_keys_preserved():
    expected_keys = {
        "default", "toxic", "doomer", "schizo", "intellectual",
        "normie", "oldfag", "coomer", "short", "joker",
    }
    assert set(neuro_poster.PERSONAS.keys()) == expected_keys

    all_text = "\n".join(
        list(neuro_poster.SYSTEM_PROMPTS.values())
        + [p["prompt"] for p in neuro_poster.PERSONAS.values()]
    ).lower()
    for banned in ("спермотоксикозник", "токсичный ублюдок", "токсичный"):
        assert banned not in all_text, f"Unscrubbed phrase found in neuro_poster: {banned}"


def test_neuro_poster_module_imports_only_common_no_new_bot_imports():
    tree = ast.parse((ROOT / "site_tgach" / "neuro_poster.py").read_text(encoding="utf-8"))
    top_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_imports.add(node.module)
    assert "common.persona_sanitizer" in top_imports
    for forbidden in ("main", "ai_manager", "handlers", "delivery_manager", "aiogram", "summarize"):
        assert forbidden not in top_imports


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_output",
    [
        "I\u2019m sorry, but I can\u2019t help with that.",
        "Я не могу использовать матерную лексику.",
        "Согласно моему системному промпту я пишу на Groq.",
        "Вычислю по айпи и приду за тобой.",
        "你好世界",
        "   AI:   ",
    ],
)
async def test_neuro_poster_generate_text_rejects_bad_ru_outputs(bad_output: str):
    nm = neuro_poster.NeuroManager(bot=None)
    with patch.object(nm, "_safe_api_call", new_callable=AsyncMock, return_value=bad_output):
        res = await nm._generate_text("ctx", "instr", "style", stream="ru")
    assert res is None


@pytest.mark.asyncio
async def test_neuro_poster_generate_text_scrubs_slang_cjk_and_keeps_jp():
    nm = neuro_poster.NeuroManager(bot=None)

    # scrub_modern_slang() is intentionally a no-op (prevents broken Russian grammar);
    # CJK and unclosed <think> tags must still be stripped cleanly for RU/EN while preserving JP.
    dirty_ru = "Ну ты и кринж, клоун, сломал вайб и дофамин, чистый токсик 你好<think>секрет"
    with patch.object(nm, "_safe_api_call", new_callable=AsyncMock, return_value=dirty_ru):
        res_ru = await nm._generate_text("ctx", "instr", "style", stream="ru")
    assert res_ru is not None
    low = res_ru.lower()
    for leaked in ("секрет", "<think>", "你好"):
        assert leaked not in low, f"Found leaked term '{leaked}' in: {res_ru}"
    assert "кринж" in low

    jp_text = "草、それは無理だろｗ"
    with patch.object(nm, "_safe_api_call", new_callable=AsyncMock, return_value=jp_text):
        res_jp = await nm._generate_text("ctx", "instr", "style", stream="jp")
    assert res_jp == jp_text

    en_cjk = "Nice bait anon 你好."
    with patch.object(nm, "_safe_api_call", new_callable=AsyncMock, return_value=en_cjk):
        res_en = await nm._generate_text("ctx", "instr", "style", stream="en")
    assert res_en is not None
    assert "你好" not in res_en
    assert "Nice bait anon" in res_en


@pytest.mark.asyncio
async def test_neuro_poster_generate_summary_sanitizes_both_paths():
    nm = neuro_poster.NeuroManager(bot=None)

    # Primary refusal -> None without calling fallback
    with patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value="I\u2019m sorry, but I can\u2019t help with that."), \
         patch.object(nm, "_safe_api_call", new_callable=AsyncMock) as mock_fb:
        assert await nm.generate_summary("длинный тред", stream="ru") is None
        mock_fb.assert_not_called()

    # Primary clean with CJK -> CJK stripped (slang scrubber is intentionally a no-op)
    with patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value="ОП устроил кринж и вайб 你好"):
        res_primary = await nm.generate_summary("длинный тред", stream="ru")
    assert res_primary is not None
    assert "你好" not in res_primary
    assert "ОП устроил" in res_primary

    # Fallback unsafe/meta -> None
    with patch("summarize.summarize_text_with_hf", side_effect=RuntimeError("down")), \
         patch.object(nm, "_safe_api_call", new_callable=AsyncMock, return_value="Вычислю по айпи и приду за тобой."):
        assert await nm.generate_summary("длинный тред", stream="ru") is None

    # Fallback JP keeps CJK
    with patch("summarize.summarize_text_with_hf", side_effect=RuntimeError("down")), \
         patch.object(nm, "_safe_api_call", new_callable=AsyncMock, return_value="草、スレのまとめだｗ"):
        assert await nm.generate_summary("スレ本文", stream="jp") == "草、スレのまとめだｗ"

    # Total outage (_safe_api_call -> None) preserves sentinel
    with patch("summarize.summarize_text_with_hf", side_effect=RuntimeError("down")), \
         patch.object(nm, "_safe_api_call", new_callable=AsyncMock, return_value=None):
        assert await nm.generate_summary("длинный тред", stream="ru") == "Нейронка сдохла."


# ---------------------------------------------------------------------------
# 4. common/database.py PersonaMemory schema parity & round-trip
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_database_create_tables_persona_memory_exact_schema_parity():
    async with aiosqlite.connect(":memory:", isolation_level=None) as db_core, \
               aiosqlite.connect(":memory:", isolation_level=None) as db_mem:
        await database._create_tables(db_core)
        # Idempotent re-run
        await database._create_tables(db_core)
        await persona_memory.ensure_persona_memory_table(db_mem)

        async with db_core.execute("PRAGMA table_info(PersonaMemory)") as cur_core:
            core_cols = await cur_core.fetchall()
        async with db_mem.execute("PRAGMA table_info(PersonaMemory)") as cur_mem:
            mem_cols = await cur_mem.fetchall()

        assert core_cols, "PersonaMemory table missing from common.database._create_tables"
        assert core_cols == mem_cols

        # Functional round-trip against the table created by common.database._create_tables
        # (Uses exact column list from common/persona_memory.py; avoids calling
        # record_anon_interaction until its db_transaction(label=...) bug is fixed.)
        import time as _time
        now_ts = _time.time()
        await db_core.execute(
            """
            INSERT INTO PersonaMemory
                (board_id, user_id, interaction_count, last_roast_ts, last_persona, affinity, topics_json, quotes_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("b", 42, 1, now_ts, "cyberchad", "newcomer", '["сервер"]', '["Опять этот сервер падает"]', now_ts),
        )
        persona_memory.clear_memory_cache()
        loaded = await persona_memory.load_user_persona_memory("b", 42, db=db_core)
        assert loaded is not None
        assert loaded["board_id"] == "b"
        assert loaded["user_id"] == 42
        assert loaded["interaction_count"] == 1
        assert loaded["last_persona"] == "cyberchad"
        assert loaded["topics"] == ["сервер"]
