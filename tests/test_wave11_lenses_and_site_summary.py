# -*- coding: utf-8 -*-
"""Wave 11 Worker 5 tests:
1. Groq 8K system prompt cap preserves CRITICAL OUTPUT FORMAT RULES & CONTENT & GROUNDING RULES.
2. output_format='bbcode' skips HTML-only footer and preserves BBCode in sanitizer/media-only/neuro_poster.
3. 8 rotating editorial summary lenses (weights, anti-repeat deque, <=900 chars, zero 2020s slang, structure).
4. [ContentType.*] stripping in media-only detection and LLM dump preprocessing.
5. data/text_assets.json RU prompt trim (valid UTF-8 no BOM, no 100+ word dumps, zero slang/LE/self-harm).
6. site_tgach/main.py optimize_thread_context enriched format & /api/summary/ FileRegistry/VoiceTranscriptions enrichment.
"""
from __future__ import annotations

import ast
from collections import deque
import json
from pathlib import Path
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from starlette.requests import Request

import site_tgach.main as site_main
import site_tgach.neuro_poster as neuro_poster
import summarize

ROOT = Path(__file__).resolve().parent.parent

SLANG_2020S_RE = re.compile(
    r"кринж|клоун|вайб|дофамин|токсик|токсич|ред[\s-]*флаг|эксперт\w*\s+диванн|отдел\s*к",
    re.I,
)
UNSAFE_AND_SLUR_RE = re.compile(
    r"\bцп\b|лол[ияюеёйь]|лоликон|лолиц|loli|фбр|\bfbi\b|фсб|отдел\s*к|"
    r"вскройся|повесься|суицид|выйди\s+в\s+окно|сдохни|убейся|"
    r"вычисл\w*\s+по\s+айпи|пидораха|хохол|кацап|москаль|цыган",
    re.I,
)


@pytest_asyncio.fixture(autouse=True)
async def reset_wave11_state():
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    summarize._RECENT_SUMMARY_LENSES.clear()
    await summarize.close_shared_http_client()
    yield
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    summarize._RECENT_SUMMARY_LENSES.clear()
    await summarize.close_shared_http_client()


# ---------------------------------------------------------------------------
# 1. Groq 8K prompt truncation preserves format & grounding rules
# ---------------------------------------------------------------------------


def test_cap_system_instruction_preserves_footer_and_caps_at_8000():
    base_head = "НАЧАЛО РОЛИ: разбор треда. "
    base_mid = "БЛА-БЛА ШУМ. " * 900
    base_tail = "КОНЕЦ ПЕРСОНАЛЬНОЙ УСТАНОВКИ."
    extra = (
        "\n\nCRITICAL OUTPUT FORMAT RULES:\nALLOWED tags (ONLY these): <b>, <i>."
        "\n\nCONTENT & GROUNDING RULES:\n- Cite >>123456."
    )
    capped = summarize._cap_system_instruction(base_head + base_mid + base_tail, extra, max_chars=8000)
    assert len(capped) <= 8000
    assert capped.startswith("НАЧАЛО РОЛИ:")
    assert "КОНЕЦ ПЕРСОНАЛЬНОЙ УСТАНОВКИ." in capped
    assert capped.endswith(extra)
    assert "CRITICAL OUTPUT FORMAT RULES:" in capped
    assert "CONTENT & GROUNDING RULES:" in capped


@pytest.mark.asyncio
async def test_groq_8k_truncation_keeps_format_and_grounding_rules_end_to_end():
    huge_prompt = "Сделай саммари треда. " + ("Пояснительная вода. " * 600) + " Финал промпта."
    assert len(huge_prompt) > 10000

    captured_sys: list[str] = []
    mock_client = AsyncMock()

    async def mock_create(**kwargs):
        captured_sys.append(kwargs["messages"][0]["content"])
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "⚡ <b>Тест</b> >>101"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = mock_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf(
            huge_prompt,
            "Анон #101: Проверяем сохранение футера при 8K лимите Groq.",
            model_preference="groq",
        )

    assert ">>101" in res
    assert len(captured_sys) == 1
    sent_sys = captured_sys[0]
    assert len(sent_sys) <= 8000
    assert "CRITICAL OUTPUT FORMAT RULES:" in sent_sys
    assert "CONTENT & GROUNDING RULES:" in sent_sys
    assert "Финал промпта." in sent_sys


# ---------------------------------------------------------------------------
# 2. output_format="bbcode" & neuro_poster integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_output_format_bbcode_skips_html_only_footer():
    captured_sys: list[str] = []
    mock_client = AsyncMock()

    async def mock_create(**kwargs):
        captured_sys.append(kwargs["messages"][0]["content"])
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "[b]Главный срач[/b]\n>цитата >>555"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = mock_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf(
            "Сделай summary треда в BBCode [b]жирный[/b]",
            "OP >>555: Спор о базе данных.",
            model_preference="groq",
            output_format="bbcode",
        )

    assert res == "[b]Главный срач[/b]\n>цитата >>555"
    assert len(captured_sys) == 1
    sent_sys = captured_sys[0]
    assert "CRITICAL OUTPUT FORMAT RULES" not in sent_sys
    assert "ALLOWED tags (ONLY these): <b>" not in sent_sys
    assert "Telegram Bot API HTML parser" not in sent_sys
    assert "OUTPUT FORMAT RULES (BBCode):" in sent_sys
    assert "CONTENT & GROUNDING RULES:" in sent_sys


def test_sanitize_summary_html_and_media_only_support_bbcode():
    raw_bb = "[b]Заголовок[/b]\n>гринтекст<think>секрет</think><｜DSML｜bad>"
    cleaned = summarize.sanitize_summary_html(raw_bb, output_format="bbcode")
    assert "[b]Заголовок[/b]" in cleaned
    assert ">гринтекст" in cleaned
    assert "секрет" not in cleaned
    assert "DSML" not in cleaned

    media_bb = summarize.summarize_media_only_dump(
        "Анон: [ContentType.PHOTO]\nАнон: [ContentType.VOICE]",
        output_format="bbcode",
    )
    assert "[b]" in media_bb and "<b>" not in media_bb
    assert "фото: 1" in media_bb
    assert "голосовых: 1" in media_bb


@pytest.mark.asyncio
async def test_neuro_poster_generate_summary_passes_bbcode_and_keeps_isolation():
    nm = neuro_poster.NeuroManager(bot=None)
    mock_fn = AsyncMock(return_value="[b]Итог[/b] треда")
    with patch("summarize.summarize_text_with_hf", new=mock_fn):
        res = await nm.generate_summary("OP: длинный спор | >>2: ответ", stream="ru")
    assert res == "[b]Итог[/b] треда"
    mock_fn.assert_awaited_once()
    assert mock_fn.call_args.kwargs.get("output_format") == "bbcode"

    tree = ast.parse((ROOT / "site_tgach" / "neuro_poster.py").read_text(encoding="utf-8"))
    top_imports = {
        (alias.name.split(".")[0] if isinstance(node, ast.Import) else node.module)
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [MagicMock(name=node.module)])
    }
    for forbidden in ("main", "ai_manager", "handlers", "delivery_manager", "aiogram", "summarize"):
        assert forbidden not in top_imports


# ---------------------------------------------------------------------------
# 3. 8 rotating editorial summary lenses
# ---------------------------------------------------------------------------


def test_eight_summary_lenses_contracts_weights_and_hygiene():
    expected_keys = {
        "tabloid", "court", "sport", "pathologist",
        "staff", "bartender", "inquisitor", "overseer",
    }
    lenses = summarize.SUMMARY_LENSES
    assert len(lenses) == 8
    assert {l["key"] for l in lenses} == expected_keys

    weights = {str(l["key"]): float(l["weight"]) for l in lenses}
    assert abs(sum(weights.values()) - 1.0) < 1e-9
    assert weights["tabloid"] == max(weights.values())
    assert weights["inquisitor"] <= 0.10
    assert weights["overseer"] <= 0.10

    for lens in lenses:
        prompt = str(lens["prompt"])
        key = str(lens["key"])
        assert len(prompt) <= 900, f"Lens {key} exceeds 900 chars ({len(prompt)})"
        assert "⚡ <b>Заголовок</b>" in prompt, f"Lens {key} missing header format"
        assert ">>post_num" in prompt, f"Lens {key} missing >>post_num requirement"
        assert "цитат" in prompt.lower(), f"Lens {key} missing quote requirement"
        assert "<blockquote expandable>" in prompt, f"Lens {key} missing expandable blockquote"
        assert not SLANG_2020S_RE.search(prompt), f"Lens {key} has 2020s slang: {prompt}"
        assert not UNSAFE_AND_SLUR_RE.search(prompt), f"Lens {key} has unsafe token: {prompt}"
        assert "более 100 понятий" not in prompt.lower()


def test_pick_summary_lens_never_repeats_twice_in_a_row():
    # Stateful per-board deque
    prev = None
    seen = set()
    for _ in range(200):
        lens = summarize.pick_summary_lens("b")
        cur = str(lens["key"])
        assert cur != prev, f"Repeated lens {cur} back-to-back"
        prev = cur
        seen.add(cur)
    assert len(seen) >= 6

    # Explicit caller deque (non-mutated, still avoids repeat)
    dq: deque[str] = deque(["tabloid", "court"], maxlen=2)
    for _ in range(50):
        lens = summarize.pick_summary_lens("vg", recent_lenses=dq)
        assert lens["key"] not in ("tabloid", "court")
    assert list(dq) == ["tabloid", "court"]


# ---------------------------------------------------------------------------
# 4. [ContentType.*] stripping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_content_type_tokens_detected_and_stripped():
    media_dump = "Анон: [ContentType.PHOTO]\nАнон: [ContentType.STICKER]\nАнон: [ContentType.VIDEO_NOTE]"
    assert summarize.is_media_only_dump(media_dump) is True
    media_res = summarize.summarize_media_only_dump(media_dump)
    assert "фото: 1" in media_res
    assert "стикеров: 1" in media_res
    assert "кружков: 1" in media_res

    mixed = "Анон #1: [ContentType.PHOTO] Смотрите мой конфиг\nАнон #2: [ContentType.TEXT] Норм"
    assert summarize.is_media_only_dump(mixed) is False
    assert "[ContentType." not in summarize.strip_content_type_tags(mixed)
    assert "Смотрите мой конфиг" in summarize.strip_content_type_tags(mixed)

    captured_dumps: list[str] = []
    mock_client = AsyncMock()

    async def mock_create(**kwargs):
        captured_dumps.append(kwargs["messages"][1]["content"])
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "<b>Суть</b>"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = mock_create
    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        await summarize.dispatch_llm_completion("Сделай саммари", mixed, model_preference="groq")

    assert len(captured_dumps) == 1
    assert "ContentType." not in captured_dumps[0]
    assert "Смотрите мой конфиг" in captured_dumps[0]


# ---------------------------------------------------------------------------
# 5. data/text_assets.json RU trim integrity
# ---------------------------------------------------------------------------


def test_text_assets_ru_summary_and_roast_prompts_trimmed_and_clean():
    raw = (ROOT / "data" / "text_assets.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    data = json.loads(raw.decode("utf-8"))

    for key in (
        "SUMMARIZE_PROMPTS_BOARD",
        "SUMMARIZE_PROMPTS_BOARD_SHORT",
        "SUMMARIZE_PROMPTS_BOARD_LONG",
        "ROAST_PROMPTS",
    ):
        entries = data[key]
        assert entries, f"{key} must stay non-empty"
        for idx, text in enumerate(entries):
            assert "более 100 понятий" not in text.lower(), f"Bloated dump remains in {key}[{idx}]"
            assert not SLANG_2020S_RE.search(text), f"2020s slang in {key}[{idx}]"
            assert not UNSAFE_AND_SLUR_RE.search(text), f"Unsafe token in {key}[{idx}]"
            assert len(text) < 2200, f"{key}[{idx}] still unexpectedly bloated ({len(text)} chars)"


# ---------------------------------------------------------------------------
# 6. site_tgach/main.py optimize_thread_context & /api/summary/ enrichment
# ---------------------------------------------------------------------------


def test_optimize_thread_context_enriched_metadata_and_media_voice():
    op_post = {
        "post_num": 100,
        "author_id": 999888777,
        "content": {
            "text": "<b>ОП-пост</b> [ContentType.PHOTO] про миграцию БД",
            "files": [{"original_file_id": "img_op_1"}],
        },
    }
    replies = [
        {
            "post_num": 101,
            "author_id": 111222333,
            "reply_to_post_num": 100,
            "content": {"text": "Не согласен с таким планом"},
        },
        {
            "post_num": 102,
            "author_id": 999888777,
            "reply_to_post_num": 101,
            "content": {
                "text": "",
                "files": [{"original_file_id": "voice_102"}],
            },
        },
    ]
    ctx = site_main.optimize_thread_context(
        op_post,
        replies,
        media_descriptions={"img_op_1": "Скриншот графа блокировок SQLite WAL"},
        voice_transcriptions={"voice_102": "Нужно завернуть запись в транзакцию"},
    )

    assert "OP >>100 [" in ctx
    assert ">>101 [" in ctx and "-> >>100:" in ctx
    assert ">>102 [" in ctx and "-> >>101:" in ctx
    assert "[media: Скриншот графа блокировок SQLite WAL]" in ctx
    assert "[voice: Нужно завернуть запись в транзакцию]" in ctx
    assert "ContentType." not in ctx
    assert "999888777" not in ctx
    assert "111222333" not in ctx

    parts = ctx.split(" | ")
    op_hash = re.search(r"\[([0-9a-f]{6})\]", parts[0]).group(1)
    r1_hash = re.search(r"\[([0-9a-f]{6})\]", parts[1]).group(1)
    r2_hash = re.search(r"\[([0-9a-f]{6})\]", parts[2]).group(1)
    assert op_hash == r2_hash
    assert op_hash != r1_hash


@pytest.mark.asyncio
async def test_api_thread_summary_enriches_from_file_registry_and_voice_transcriptions():
    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            self._iter = iter(self._rows)
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration:
                raise StopAsyncIteration

    class _FakeConn:
        def __init__(self):
            self.queries = []

        def execute(self, sql, params):
            self.queries.append((sql, params))
            if "FileRegistry" in sql:
                return _FakeCursor([("fid_img", "Схема транзакций")])
            if "VoiceTranscriptions" in sql:
                return _FakeCursor([("fid_voice", "Голосовая заметка про дедлок")])
            return _FakeCursor([])

    class _FakeConnCM:
        def __init__(self, conn):
            self._conn = conn

        async def __aenter__(self):
            return self._conn

        async def __aexit__(self, *args):
            return False

    fake_conn = _FakeConn()
    captured_inputs: list[str] = []

    async def fake_gen_summary(text, stream):
        captured_inputs.append(text)
        return "[b]Сводка[/b] треда"

    mock_neuro = MagicMock()
    mock_neuro.generate_summary = AsyncMock(side_effect=fake_gen_summary)
    prev_neuro = getattr(site_main.app.state, "neuro_manager", None)
    site_main.app.state.neuro_manager = mock_neuro

    mock_backend = AsyncMock()
    mock_backend.get.return_value = None

    op_post = {
        "post_num": 700,
        "author_id": 42,
        "content": {
            "text": "Подробный разбор проблемы с блокировками в очереди задач.",
            "files": [{"original_file_id": "fid_img"}],
        },
    }
    replies = [
        {
            "post_num": 701,
            "author_id": 43,
            "reply_to_post_num": 700,
            "content": {"text": "Поддерживаю", "files": [{"original_file_id": "fid_voice"}]},
        }
    ]
    req = Request({
        "type": "http",
        "method": "GET",
        "path": "/api/summary/700",
        "headers": [],
        "client": ("127.0.0.88", 12345),
        "session": {},
        "app": site_main.app,
    })
    req.state.stream = "ru"

    try:
        with patch("site_tgach.main.get_post_count_in_thread", new_callable=AsyncMock, return_value=2), \
             patch("site_tgach.main.FastAPICache.get_backend", return_value=mock_backend), \
             patch("site_tgach.main.get_thread_by_op_post", new_callable=AsyncMock, return_value=(op_post, replies)), \
             patch("site_tgach.main.get_db_connection", return_value=_FakeConnCM(fake_conn)):
            resp = await site_main.api_thread_summary(700, req)
    finally:
        site_main.app.state.neuro_manager = prev_neuro

    assert resp["summary"] == "[b]Сводка[/b] треда"
    assert len(captured_inputs) == 1
    ctx = captured_inputs[0]
    assert ">>700" in ctx and ">>701" in ctx and "-> >>700" in ctx
    assert "[media: Схема транзакций]" in ctx
    assert "[voice: Голосовая заметка про дедлок]" in ctx
