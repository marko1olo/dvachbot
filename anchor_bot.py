# -*- coding: utf-8 -*-
"""
anchor_bot.py — THE ANCHOR (Мудрый Чед) / OMNISENSE

Autonomous periodic bot-persona that triggers every ~N messages OR every ~T seconds,
picks context from recent message history, fires a cold analytical reply.

Trigger logic (per board):
 - message counter: every MSG_INTERVAL messages posted on the board
 - time guard: no sooner than MIN_INTERVAL_SEC since last Anchor post
 - hard cap: no more than MAX_PER_HOUR posts per board per hour
"""
from __future__ import annotations

import asyncio
import os
import random
import re
import time
from collections import defaultdict, deque
from typing import TYPE_CHECKING, Any, Union

from common.persona_memory import (
    get_recent_persona_outputs,
    record_recent_persona_output,
)
from common.persona_roster import (
    PERSONA_ROSTER,
    PersonaSpec,
    all_persona_fallback_lines,
    pick_anchor_persona,
    pick_voice_preset_for_persona,
)
from common.persona_sanitizer import (
    build_length_mirror_hint,
    is_llm_refusal,
    is_similar_recent_output,
    pick_non_repeating_fallback,
    sanitize_persona_output,
)

if TYPE_CHECKING:
    from aiogram import Bot

# ──────────────────────────────────────────
# TUNABLE CONSTANTS
# ──────────────────────────────────────────
MSG_INTERVAL: int = 90            # fire after every N messages on a board (anti-flood tuned from 40)
MIN_INTERVAL_SEC: float = 1800.0  # no sooner than 30 min since last post (tuned from 600s)
MAX_PER_HOUR: int = 2             # hard cap: max posts per board per hour (tuned from 4)
CONTEXT_WINDOW: int = 15          # how many recent messages to sample for context
ANCHOR_TTS_TIMEOUT_SEC: float = 92.0  # > Edge 4-tier male (55.2s) + Piper (15s) + gTTS (12s) + FFmpeg DSP (8s)
ANCHOR_CAPTION_MAX_LEN: int = 80   # short crisp persona header (<80 chars, matches broadcaster.py)

# Distinct male Piper voice model hints per character (auto-falls back if a model is absent)
PERSONA_PREFERRED_MODELS: dict[str, tuple[str | None, ...]] = {
    "cyberchad": (None,),  # rotate across all installed male models
    "bunker_schizo": ("ru_RU-dmitri-medium.onnx", "ru_RU-denis-medium.onnx"),
    "oldfag_2007": ("ru_RU-ruslan-medium.onnx",),
    "interrogator": ("ru_RU-dmitri-medium.onnx",),
    "night_doomer": ("ru_RU-ruslan-medium.onnx", "ru_RU-denis-medium.onnx"),
}

_SYSTEM_NOISE_MARKERS: tuple[str, ...] = (
    "🔥 киберчед",
    "🔥 cyberchad",
    "разъёб от киберчеда",
    "разъеб от киберчеда",
    "сводка дежурного по 5g",
    "ворчание олдфага-2007",
    "допрос бати-дознавателя",
    "выдох ночного думера",
    "нейронка",
    "/market",
    "/auction",
    "рынок открыт",
    "лот #",
    "ставка принята",
    "розыгрыш заверш",
    "лимит запросов",
    "слишком часто",
    "подождите перед следующим",
    "аукцион завершён",
    "аукцион начался",
    "системное сообщение",
    "предупреждение модерации",
    "вы временно ограничены",
    "бан-лист",
)
_SEEDED_BOARDS: set[str] = set()

# ──────────────────────────────────────────
# STATE  (module-level, no persistence)
# ──────────────────────────────────────────
_msg_counter: dict[str, int] = defaultdict(int)
_last_anchor_ts: dict[str, float] = defaultdict(float)
_hourly_count: dict[str, deque] = defaultdict(lambda: deque())
_in_flight_ts: dict[str, float] = {}
_IN_FLIGHT_MAX_SEC: float = ANCHOR_TTS_TIMEOUT_SEC + 90.0

# ──────────────────────────────────────────
# BACKWARD-COMPATIBLE EXPORTS (SSOT: common/persona_roster.py)
# ──────────────────────────────────────────
ANCHOR_SYSTEM_PROMPT: str = PERSONA_ROSTER["cyberchad"].system_prompt
ANCHOR_FALLBACK_ROASTS: list[str] = list(all_persona_fallback_lines())


def is_gemini_service_refusal(text: str | None) -> bool:
    """
    Delegates EN/RU LLM safety-refusal detection to the shared SSOT sanitizer
    (common.persona_sanitizer.is_llm_refusal).
    """
    return is_llm_refusal(text)


def _prune_hourly(board_id: str, now: float) -> None:
    dq = _hourly_count[board_id]
    while dq and now - dq[0] > 3600.0:
        dq.popleft()


def _record_anchor_success(board_id: str, now: float | None = None) -> None:
    """Commits counter reset, cooldown timestamp, and hourly cap only after a successful post."""
    ts = time.time() if now is None else now
    _prune_hourly(board_id, ts)
    _msg_counter[board_id] = 0
    _last_anchor_ts[board_id] = ts
    _hourly_count[board_id].append(ts)


def anchor_tick(board_id: str) -> bool:
    """
    Called on every new non-system post. Returns True when The Anchor should fire.
    Counter reset, cooldown, and hourly cap are committed strictly when fire_anchor_post() succeeds.
    An in-flight marker prevents duplicate concurrent spawns while a post is generating.
    """
    _msg_counter[board_id] += 1
    now = time.time()

    in_flight_since = _in_flight_ts.get(board_id)
    if in_flight_since is not None and (now - in_flight_since) < _IN_FLIGHT_MAX_SEC:
        return False

    time_since_last = now - _last_anchor_ts[board_id]
    if time_since_last < MIN_INTERVAL_SEC:
        return False

    # Trigger conditions:
    # 1. Active flow: reached MSG_INTERVAL (90) messages since last post (and >= MIN_INTERVAL_SEC)
    # 2. Quiet steady flow: reached >= 10 messages AND >= 2 * MIN_INTERVAL_SEC (3600s / 60 min)
    is_count_trigger = (_msg_counter[board_id] >= MSG_INTERVAL)
    is_time_trigger = (time_since_last >= (2.0 * MIN_INTERVAL_SEC) and _msg_counter[board_id] >= 10)

    if not (is_count_trigger or is_time_trigger):
        return False

    _prune_hourly(board_id, now)
    if len(_hourly_count[board_id]) >= MAX_PER_HOUR:
        return False

    _in_flight_ts[board_id] = now
    return True


async def _seed_recent_outputs_from_db(board_id: str, *, db=None) -> int:
    """
    Restart-proof anti-repeat: seeds recent persona outputs from the last 8 Anchor/Cyberchad
    posts via read-only SELECT when in-memory history is empty.
    """
    import json

    seeded = 0
    try:
        if db is None:
            from common.db_pool import get_pool
            db = await get_pool()
        async with db.execute(
            """
            SELECT content FROM Posts
            WHERE board_id = ? AND author_id = 0 AND (
                content LIKE '%"is_anchor": true%' OR content LIKE '%"is_anchor":true%'
                OR content LIKE '%"is_cyberchad": true%' OR content LIKE '%"is_cyberchad":true%'
            )
            ORDER BY post_num DESC
            LIMIT 8
            """,
            (board_id,),
        ) as cur:
            rows = await cur.fetchall()
        texts: list[str] = []
        for row in rows:
            raw_c = row[0] if row else None
            if not raw_c or not isinstance(raw_c, str):
                continue
            try:
                c = json.loads(raw_c)
            except Exception:
                continue
            if not isinstance(c, dict) or not (c.get("is_anchor") or c.get("is_cyberchad")):
                continue
            txt = str(c.get("roast_text") or c.get("text") or "").strip()
            if len(txt) >= 10:
                texts.append(txt)
        for txt in reversed(texts):
            record_recent_persona_output(board_id, txt)
            seeded += 1
    except Exception as exc:
        print(f"[Anchor] Recent output DB seed skipped for '{board_id}': {exc}", flush=True)
    return seeded


def _filter_context_lines(
    messages: Union[list[str], str],
    recent_outputs: list[str] | None = None,
) -> list[str]:
    """Removes system announcements, /market & /auction ads, rate-limit notices, and Anchor's own lines."""
    raw_lines = messages.splitlines() if isinstance(messages, str) else list(messages or [])
    recent_norms = {
        re.sub(r"\s+", " ", r.strip().lower())
        for r in (recent_outputs or [])
        if r and len(r.strip()) >= 12
    }
    is_rate_limit_fn: Any = None
    try:
        from handlers.message_router import is_rate_limit_rejection_post as _rl_check
        is_rate_limit_fn = _rl_check
    except Exception:
        is_rate_limit_fn = None

    kept: list[str] = []
    for item in raw_lines:
        if not isinstance(item, str):
            continue
        line = item.strip()
        if not line:
            continue
        low = line.lower()
        if any(marker in low for marker in _SYSTEM_NOISE_MARKERS):
            continue
        if is_rate_limit_fn is not None:
            try:
                if is_rate_limit_fn({"text": line}):
                    continue
            except Exception:
                pass
        norm = re.sub(r"\s+", " ", low)
        if norm in recent_norms or any(rn[:40] in norm for rn in recent_norms if len(rn) >= 40):
            continue
        kept.append(line)
    return kept


def _build_anchor_prompt(
    messages: Union[list[str], str],
    *,
    persona: PersonaSpec | None = None,
    recent_outputs: list[str] | None = None,
) -> str:
    filtered = _filter_context_lines(messages, recent_outputs=recent_outputs)
    if not filtered:
        context = "В треде тихо. Отпусти короткую язвительную реплику в своём стиле."
        target_sample = ""
    else:
        tail = filtered[-CONTEXT_WINDOW:]
        context = "\n".join(f"• {m[:300]}" for m in tail)
        target_sample = tail[-1] if tail else ""

    length_hint = build_length_mirror_hint(target_sample)
    recent_block = ""
    if recent_outputs:
        recent_lines = [r.strip()[:180] for r in recent_outputs[-6:] if r and r.strip()]
        if recent_lines:
            formatted_recent = "\n".join(f"- {line}" for line in recent_lines)
            recent_block = (
                "\n\n=== [БЛОК 5] НЕДАВНИЕ РЕПЛИКИ ПЕРСОН (НЕ ПОВТОРЯТЬ!) ===\n"
                f"{formatted_recent}\n"
                "Запрещено повторять их зачины, формулировки, образы или мораль — зайди с нового угла."
            )

    persona_line = f"Ты сейчас в образе: {persona.title}." if persona else ""
    return (
        f"=== ПОСЛЕДНИЕ СООБЩЕНИЯ В ТРЕДЕ ===\n{context}"
        f"{recent_block}\n\n"
        "=== ЗАДАЧА ===\n"
        f"{persona_line} {length_hint} "
        "Отреагируй точно на конкретные слова или ситуацию из треда, смешно и хлёстко, строго в характере. "
        "Без морали, без пересказа и без шаблонных заходов.\n\n"
        "ТВОЙ ОТВЕТ (только чистый текст реплики под озвучку):"
    )


def _format_anchor_caption(spec: PersonaSpec, reply_text: str) -> str:
    """Returns short crisp persona caption (<80 chars, NO <tg-spoiler> per broadcaster contract)."""
    _ = reply_text  # full transcript stays in content['roast_text']
    return spec.caption.strip()[:ANCHOR_CAPTION_MAX_LEN]


def _validate_and_sanitize_candidate(
    raw: str | None,
    recent_outputs: list[str],
) -> tuple[str, str]:
    """Returns (cleaned_text, reason) where reason == 'ok' only when safe, non-empty, and non-repeating."""
    if not raw or not isinstance(raw, str) or "Нейронка" in raw:
        return "", "llm_error"
    cleaned, status = sanitize_persona_output(
        raw,
        recent_outputs=recent_outputs,
        strip_slang=True,
        check_safety=True,
    )
    if status != "ok":
        return "", status
    if len(cleaned) < 5:
        return "", "too_short"
    if is_similar_recent_output(cleaned, recent_outputs):
        return "", "duplicate"
    return cleaned, "ok"


async def generate_anchor_reply(
    context_messages: Union[list[str], str],
    *,
    board_id: str = "b",
    persona: PersonaSpec | None = None,
    recent_outputs: list[str] | None = None,
) -> str | None:
    spec = persona or pick_anchor_persona(board_id)
    recent = list(recent_outputs) if recent_outputs is not None else get_recent_persona_outputs(board_id)
    try:
        from summarize import summarize_text_with_hf

        prompt = spec.system_prompt
        user_text = _build_anchor_prompt(context_messages, persona=spec, recent_outputs=recent)

        # 1. Try Primary LLM (Gemini Persona)
        raw_primary = await summarize_text_with_hf(
            prompt=prompt,
            text_dump=user_text,
            model_preference="persona",
        )
        reply, status = _validate_and_sanitize_candidate(raw_primary, recent)

        # 2. Retry once with Groq Llama on failure, refusal, meta/unsafe leak, or repeat
        if status != "ok":
            print(
                f"[Anchor:{spec.persona_id}] Primary output rejected ({status}). Retrying Groq Llama.",
                flush=True,
            )
            raw_fallback = await summarize_text_with_hf(
                prompt=prompt,
                text_dump=user_text,
                model_preference="llama",
            )
            reply, status = _validate_and_sanitize_candidate(raw_fallback, recent)

        # 3. Deterministic non-repeating in-character fallback
        if status != "ok":
            print(
                f"[Anchor:{spec.persona_id}] Fallback LLM rejected ({status}). Using non-repeating cast line.",
                flush=True,
            )
            reply = pick_non_repeating_fallback(spec.fallback_lines, recent)

        if len(reply) > 600:
            reply = reply[:597] + "..."
        return reply if reply else pick_non_repeating_fallback(spec.fallback_lines, recent)

    except Exception as e:
        print(f"[Anchor:{spec.persona_id}] LLM generation failed: {e}. Using non-repeating cast line.", flush=True)
        return pick_non_repeating_fallback(spec.fallback_lines, recent)


async def trigger_anchor_post(bot: "Bot", board_id: str, stream: str) -> bool:
    """
    Convenience helper called from main.py message handlers when anchor_tick(board_id) is True.
    Fetches the board atmosphere context and triggers fire_anchor_post.
    """
    try:
        import __main__ as _main
        atmosphere = await _main.build_board_atmosphere_context(board_id, limit=15)
        return await fire_anchor_post(bot, board_id, stream, atmosphere)
    except Exception as e:
        print(f"[Anchor] trigger_anchor_post error: {e}", flush=True)
        return False
    finally:
        _in_flight_ts.pop(board_id, None)


async def fire_anchor_post(
    bot: "Bot",
    board_id: str,
    stream: str,
    recent_messages: Union[list[str], str],
    *,
    persona: PersonaSpec | None = None,
) -> bool:
    try:
        spec = persona or pick_anchor_persona(board_id)
        in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        recent = get_recent_persona_outputs(board_id)
        if not recent and not in_test_env and board_id not in _SEEDED_BOARDS:
            _SEEDED_BOARDS.add(board_id)
            await _seed_recent_outputs_from_db(board_id)
            recent = get_recent_persona_outputs(board_id)
        msg_count_info = len(recent_messages) if isinstance(recent_messages, list) else len(recent_messages.splitlines())
        print(
            f"[Anchor:{spec.persona_id}] Firing on board '{board_id}' ({msg_count_info} msg lines context)",
            flush=True,
        )

        if not in_test_env:
            await asyncio.sleep(random.uniform(5.0, 20.0))

        reply_text = await generate_anchor_reply(
            recent_messages,
            board_id=board_id,
            persona=spec,
            recent_outputs=recent,
        )
        if not reply_text:
            print(f"[Anchor:{spec.persona_id}] Generation returned nothing for board '{board_id}'", flush=True)
            return False

        # Second safety net before TTS: catch late refusal, unsafe line, meta leak, slang, or duplicate
        sanitized, status = sanitize_persona_output(
            reply_text,
            fallback_pool=spec.fallback_lines,
            recent_outputs=recent,
            strip_slang=True,
            check_safety=True,
        )
        if status != "ok" or not sanitized or is_similar_recent_output(sanitized, recent):
            print(
                f"[Anchor:{spec.persona_id}] Late guard replaced output ({status if status != 'ok' else 'duplicate'}).",
                flush=True,
            )
            reply_text = pick_non_repeating_fallback(spec.fallback_lines, recent)
        else:
            reply_text = sanitized

        preset_key = pick_voice_preset_for_persona(spec.persona_id)
        model_choices = PERSONA_PREFERRED_MODELS.get(spec.persona_id, (None,))
        preferred_model = random.choice(model_choices)
        print(
            f"[Anchor:{spec.persona_id}] Posting (preset={preset_key}, model={preferred_model or 'rotate'}): "
            f"'{reply_text[:80]}...' on {board_id}",
            flush=True,
        )

        from common.tts_engine import synthesize_cyberchad_voice_with_meta

        # Synthesize audio with strict male-only policy (Piper local male primary, Edge male fallback, gTTS blocked)
        try:
            voice_res = await asyncio.wait_for(
                synthesize_cyberchad_voice_with_meta(
                    reply_text,
                    preset=preset_key,
                    timeout=45.0,
                    allow_female_fallback=False,
                    preferred_model=preferred_model,
                ),
                timeout=ANCHOR_TTS_TIMEOUT_SEC,
            )
            voice_bytes = voice_res[0] if isinstance(voice_res, tuple) else voice_res
        except (asyncio.TimeoutError, Exception) as tts_err:
            err_detail = f"{type(tts_err).__name__}: {tts_err}" if str(tts_err).strip() else type(tts_err).__name__
            print(
                f"[Anchor:{spec.persona_id}] Voice synthesis timed out or failed: {err_detail}. "
                "Aborting post to prevent text leak.",
                flush=True,
            )
            return False

        in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        min_voice_size = 1 if in_test_env else 2500
        if not voice_bytes or len(voice_bytes) < min_voice_size:
            print(
                f"[Anchor:{spec.persona_id}] TTS synthesis failed or audio too small (<{min_voice_size} bytes). "
                "Aborting post to prevent text leak.",
                flush=True,
            )
            return False

        content = {
            'type': 'voice',
            'voice_bytes': voice_bytes,
            'caption': _format_anchor_caption(spec, reply_text),
            'roast_text': reply_text,
            'persona_id': spec.persona_id,
            'persona_title': spec.title,
            'is_system_message': True,
            'is_anchor': True,
            'is_ai_roast': True,
            'is_ai': True,
            'is_cyberchad': True,  # kept True so reaction_mimicry_worker / message_router allow reactions; persona_id carries identity
            'archive_allowed': True,
        }
        from common.bot_helpers import process_new_post
        import shared_state

        await process_new_post(shared_state.NewPostParams(
            bot_instance=bot,
            board_id=board_id,
            user_id=0,
            content=content,
            reply_to_post=None,
            is_shadow_muted=False,
            stream=stream,
        ))
        _record_anchor_success(board_id)
        record_recent_persona_output(board_id, reply_text)
        print(f"[Anchor:{spec.persona_id}] Voice post submitted on board '{board_id}'", flush=True)
        return True

    except Exception as e:
        import traceback
        print(f"[Anchor] Post submission failed: {e}\n{traceback.format_exc()}", flush=True)
        return False
    finally:
        _in_flight_ts.pop(board_id, None)
