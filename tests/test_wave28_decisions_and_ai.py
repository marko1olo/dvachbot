# -*- coding: utf-8 -*-
"""Wave 28 tests: Decisions Router network savings, anti-regex hygiene, Pink Elephant fix, Anchor retry guards."""
from __future__ import annotations

import json
from typing import Any
from unittest import mock

import httpx
import pytest

import ai_manager
import anchor_bot
from common import cyberchad_coordinator as coord
from common import cyberchad_decision as dec_mod
import shared_state


@pytest.fixture(autouse=True)
def _reset_wave28():
    dec_mod.clear_decision_state()
    coord.clear_coordinator_state()
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    shared_state.messages_storage.clear()
    yield
    dec_mod.clear_decision_state()
    coord.clear_coordinator_state()
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    shared_state.messages_storage.clear()


class _FakeResp:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or (json.dumps(payload, ensure_ascii=False) if payload else "")

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeClient:
    def __init__(self, handler, *args, **kwargs):
        self._handler = handler
        self.is_closed = False

    async def post(self, url: str, **kwargs):
        return await self._handler(url, kwargs)

    async def aclose(self):
        self.is_closed = True


def _ok_answers(**overrides: Any) -> dict[str, Any]:
    ans = {
        "should_respond": {"noul": 0.92, "confidence": 0.92},
        "trigger_kind": {"choice": "direct_summon", "confidence": 0.9},
        "target_mode": {"choice": "caller", "confidence": 0.9},
        "want_voice": {"noul": 0.95, "confidence": 0.9},
        "situation_tone": {"choice": "roast_burn", "confidence": 0.9},
        "duration_tier": {"choice": "medium_22s", "confidence": 0.9},
        "is_prompt_injection": {"noul": 0.02, "confidence": 0.98},
    }
    ans.update(overrides)
    return ans


# ---------------------------------------------------------------------------
# 1. Pre-gate drops live wasted human-to-human replies & medical "шиз" noise
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text,reply_to,fight", [
    ("Тян?", 644100, False),
    ("Спрашивал?", 644102, False),
    ("А мне можно?", 644082, False),
    ("Полы мыл?))", 643880, False),
    ("На локалке apache или nginx?", 643693, False),
    ("Скок срубил?", 644040, False),
    ("Это для аутистов?", 643556, False),
    ("Ты обоссанка тупая", 643617, False),
    ("Собачка, полай. Тяф тяф скажи", 643619, False),
    ("Оно и так в долларах, ты обоссаный хуесос", 644047, False),
    ("Лишь бы не с шизофрениками", None, False),
    ("Ты МУДИЛА ЕБУЧАЯ, какими такими шизофрениками?", 644005, False),
    ("Это не романтики, а шизы обоссанцы.", 643676, False),
    ("/help", None, True),
    ("/market@tgach_bot", 123, True),
])
def test_pre_gate_drops_live_wasted_calls(text: str, reply_to: int | None, fight: bool):
    ok, reason, _ = dec_mod.pre_gate_cyberchad_candidate(
        text,
        user_id=42,
        board_id="b",
        reply_to_post=reply_to,
        parent_is_ai=False,
        has_media_desc=False,
        recent_fight_active=fight,
        self_post_num=999999,
    )
    assert ok is False, f"Expected drop for {text!r}, got reason={reason}"


@pytest.mark.parametrize("text,reply_to,parent_is_ai,expected_reason", [
    (">>321 кто прав?", None, False, "reply_call_or_question"),
    (">>500 поясни за этот высер", None, False, "reply_call_or_question"),
    ("кто прав?", 321, False, "reply_call_or_question"),
    ("рассуди нас", 321, False, "reply_call_or_question"),
    ("разъеби его", 321, False, "reply_call_or_question"),
    ("обоссы его", 321, False, "reply_call_or_question"),
    ("шизик а ну твое мнение", 643512, False, "soft_alias"),
    ("дознаватель а ну скажи", 643512, False, "soft_alias"),
    ("Киберчед киберчееед", None, False, "soft_alias"),
    ("кибервайфу глянь", None, False, "soft_alias"),
    ("ну и бред", 643527, True, "reply_to_ai"),
])
def test_pre_gate_keeps_genuine_triggers(
    text: str, reply_to: int | None, parent_is_ai: bool, expected_reason: str
):
    ok, reason, _ = dec_mod.pre_gate_cyberchad_candidate(
        text,
        user_id=42,
        board_id="b",
        reply_to_post=reply_to,
        parent_is_ai=parent_is_ai,
        has_media_desc=False,
        recent_fight_active=False,
        self_post_num=999999,
    )
    assert ok is True and reason == expected_reason, f"{text!r} -> {(ok, reason)}"


# ---------------------------------------------------------------------------
# 2. Safety-blocked HTTP 400 short-circuits Tiers 2-5; non-safety 400 cascades
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_safety_400_short_circuits_while_schema_400_cascades():
    calls_safety: list[str] = []

    async def _safety_handler(url: str, kw: dict[str, Any]):
        calls_safety.append(url)
        return _FakeResp(400, {"error": {"message": "Request blocked due to PROHIBITED_CONTENT safety policy"}})

    with mock.patch.object(httpx, "AsyncClient", side_effect=lambda *a, **kw: _FakeClient(_safety_handler, *a, **kw)), \
         mock.patch.object(dec_mod, "_get_google_keys_readonly", return_value=["gk1"]), \
         mock.patch.object(dec_mod, "_get_groq_keys_readonly", return_value=["qk1"]):
        d = await dec_mod.evaluate_cyberchad_trigger(
            "киберчед тестовый блок", board_id="b", user_id=42, post_num=1
        )
    assert d.should_respond is False
    assert d.source == "decisions_safety_block"
    assert len(calls_safety) == 1
    assert "/decisions" in calls_safety[0]

    # Non-safety schema 400 still cascades into Tier 2
    dec_mod.clear_decision_state()
    calls_schema: list[str] = []
    json_ok = json.dumps({"should_respond": True, "trigger_kind": "direct_summon", "target_mode": "caller"})

    async def _schema_handler(url: str, kw: dict[str, Any]):
        calls_schema.append(url)
        if "/decisions" in url:
            return _FakeResp(400, {"error": {"message": "Invalid field 'questions'"}})
        return _FakeResp(200, {"candidates": [{"content": {"parts": [{"text": json_ok}]}}]})

    with mock.patch.object(httpx, "AsyncClient", side_effect=lambda *a, **kw: _FakeClient(_schema_handler, *a, **kw)), \
         mock.patch.object(dec_mod, "_get_google_keys_readonly", return_value=["gk1"]):
        d2 = await dec_mod.evaluate_cyberchad_trigger(
            "киберчед тест схемы", board_id="b", user_id=42, post_num=2
        )
    assert d2.should_respond is True
    assert d2.source.startswith("fallback_llm:")
    assert len(calls_schema) == 2


# ---------------------------------------------------------------------------
# 3. Cache reuses semantic decision across post_num & re-binds target_post_num
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cache_reuses_across_post_nums_and_rebinds_target():
    assert dec_mod._DECISION_CACHE_TTL_SEC == 45.0
    calls: list[str] = []

    async def _handler(url: str, kw: dict[str, Any]):
        calls.append(url)
        return _FakeResp(200, {"answers": _ok_answers()})

    with mock.patch.object(httpx, "AsyncClient", side_effect=lambda *a, **kw: _FakeClient(_handler, *a, **kw)), \
         mock.patch.object(dec_mod, "_get_google_keys_readonly", return_value=["gk1"]), \
         mock.patch.dict("os.environ", {"PYTEST_CURRENT_TEST": ""}):
        d1 = await dec_mod.evaluate_cyberchad_trigger(
            "киберчед  привет", board_id="b", user_id=42, post_num=101
        )
        d2 = await dec_mod.evaluate_cyberchad_trigger(
            "Киберчед привет", board_id="b", user_id=43, post_num=102
        )
        # Different has_media_desc misses cache cleanly
        d3 = await dec_mod.evaluate_cyberchad_trigger(
            "Киберчед привет", board_id="b", user_id=43, post_num=103, has_media_desc=True
        )
    assert d1.source == "decisions_api" and d1.target_post_num == 101
    assert d2.source == "cache" and d2.target_post_num == 102
    assert d3.source == "decisions_api" and d3.target_post_num == 103
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 4. Quote-safe persona resolution & negation precision
# ---------------------------------------------------------------------------
def test_quote_safe_persona_and_negation_precision():
    # Quoted "> кибервайфу" must not hijack author's own call to cyberchad or fallback
    assert ai_manager._resolve_target_persona_id("> кибервайфу привет\nпросто текст") == "cyberchad"
    assert ai_manager._resolve_target_persona_id("> кибервайфу привет\nкиберчед поясни") == "cyberchad"

    ans_with_quote = _ok_answers(situation_tone={"choice": "roast_burn", "confidence": 0.9})
    dec = dec_mod._parse_decisions_answers(
        ans_with_quote,
        source="decisions_api",
        text="> кибервайфу привет\nкиберчед ответь",
        post_num=50,
        parent_post_num=None,
        parent_is_ai=False,
        has_caller_amulet=False,
        has_target_amulet=False,
        recent_fight_active=False,
    )
    assert dec.persona_hint == "cyberchad"

    # Negation must block "не зовите киберчеда" yet NOT block normal "не надо покупать ладу"
    assert dec_mod._detect_explicit_body_persona("только не зовите киберчеда") is None
    assert dec_mod._detect_explicit_body_persona("киберчед, поясни зачем не надо покупать ладу") == "cyberchad"


# ---------------------------------------------------------------------------
# 5. Pink Elephant elimination in _get_ny_phase_prompt_addon
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("phase", ["nye", "hangover"])
@pytest.mark.parametrize("persona_id", ["waifu", "cyberchad", "oldfag_2007"])
def test_ny_phase_prompt_has_no_pink_elephant_nouns(phase: str, persona_id: str):
    with mock.patch("common.season_config.get_ny_event_phase", return_value=phase):
        addon = ai_manager._get_ny_phase_prompt_addon(persona_id)
    low = addon.lower()
    assert "сезонный штрих" in low
    assert "опционально" in low
    for pink in ("оливье", "петард", "похмел", "хлопуш", "шампан"):
        assert pink not in low, f"Pink elephant token {pink!r} leaked in ({phase}, {persona_id}): {addon}"
    if persona_id == "waifu" and phase == "hangover":
        assert "тёплой, игривой" in low


# ---------------------------------------------------------------------------
# 6. ai_manager honors semantic decision (no regex override!)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_intervention_respects_semantic_decision_and_skips_aggro_regex():
    # A) semantic should_respond=False MUST NOT be overridden by CYBERCHAD_NAME_REGEX
    dec_no = dec_mod.CyberchadDecision(
        should_respond=False, trigger_kind="none", source="decisions_api"
    )
    with mock.patch("ai_manager.summarize_text_with_hf", new_callable=mock.AsyncMock) as m_llm:
        fired = await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            mock.AsyncMock(),
            "b",
            123456,
            "киберчед вчера смешно ответил, не зовите его",
            post_num=700,
            decision=dec_no,
            is_rate_checked=True,
        )
    assert fired is False
    m_llm.assert_not_awaited()

    # B) semantic spontaneous_fight triggers even with ZERO aggro_patterns profanity
    dec_fight = dec_mod.CyberchadDecision(
        should_respond=True,
        trigger_kind="spontaneous_fight",
        target_mode="both",
        duration_tier="short_10s",
        source="decisions_api",
    )
    with mock.patch("ai_manager.can_fire_spontaneous", return_value=(True, "ok")), \
         mock.patch("ai_manager.is_target_worthy_for_spontaneous", return_value=(True, "ok")), \
         mock.patch("ai_manager.summarize_text_with_hf", new_callable=mock.AsyncMock, return_value='{"reply": false, "text": ""}') as m_llm2:
        fired2 = await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            mock.AsyncMock(),
            "b",
            222333,
            "Ты абсолютно не разбираешься в архитектуре, полный дилетант.",
            post_num=701,
            decision=dec_fight,
            is_rate_checked=True,
        )
    assert fired2 is False  # model returned reply=false -> Smart Silence
    m_llm2.assert_awaited_once()


# ---------------------------------------------------------------------------
# 7. Anchor noise filter, llm_error no-retry, and format retry reminder
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_anchor_preserves_human_neuro_lottery_and_guards_retries():
    ctx = anchor_bot._extract_context_data([
        ">>2001 Анон [abcd]: Эта нейронка криво рисует руки на портретах",
        ">>2002 Анон [efgh]: Жизнь после тридцати как лотерея без билетов",
        ">>2003 Анон [ijkl]: Нейронка сдохла на сервере, ошибка",
        ">>2004 Анон [mnop]: Лотерея завершена, поздравляем победителя",
    ])
    assert 2001 in ctx["worthy_candidates"]
    assert 2002 in ctx["worthy_candidates"]
    assert 2003 not in ctx["worthy_candidates"]
    assert 2004 not in ctx["worthy_candidates"]

    # Primary llm_error MUST NOT trigger redundant llama retry
    sample = [">>2001 Анон [abcd]: Купил старую бэху и ищу нормальный карбюратор в гаражах"]
    with mock.patch("summarize.summarize_text_with_hf", new_callable=mock.AsyncMock, return_value="Нейронка сдохла") as m_llm:
        res_err = await anchor_bot.generate_anchor_decision(sample, board_id="b", recent_outputs=[])
    assert res_err["reply"] is False and res_err["reason"] == "llm_error"
    assert m_llm.await_count == 1

    # Primary hallucinated_target_id retries ONCE with explicit valid ID reminder
    seen_prompts: list[str] = []

    async def _fake_llm(prompt, text_dump, **kw):
        seen_prompts.append(text_dump)
        if len(seen_prompts) == 1:
            return '{"reply": true, "target_post_num": 999999, "text": "Карбюратор для бэхи это боль."}'
        return '{"reply": true, "target_post_num": 2001, "text": "Карбюратор для старой бэхи ищут только оптимисты."}'

    with mock.patch("summarize.summarize_text_with_hf", side_effect=_fake_llm):
        res_ok = await anchor_bot.generate_anchor_decision(sample, board_id="b", recent_outputs=[])
    assert res_ok["reply"] is True and res_ok["target_post_num"] == 2001
    assert len(seen_prompts) == 2
    assert "hallucinated_target_id" in seen_prompts[1]
    assert "2001" in seen_prompts[1]
