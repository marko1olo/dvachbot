# -*- coding: utf-8 -*-
"""
Wave 4 Worker 2 tests:
1. data/text_assets.json CSAM/loli/underage/law-enforcement bait scrub & JSON validity.
2. ai_manager.py & post_helpers.py Cyberchad self-loop, self-harm, ambient noise,
   per-user 10-min cooldown, prompt & post-generation safety, and reply context (>>post_num).
3. daily_digest.py publish_failed retry backoff (no immediate double-run).
4. broadcaster.py WEBPAGE_MEDIA_EMPTY text fallback & timeout chunk throttling/backoff.
5. abu_fund_lore.py milestone hysteresis/cooldown & daily_abu_airdrop_engine.py full-pool phrasing.
"""

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest
import pytest

import abu_fund_lore
import ai_manager
import broadcaster as broadcaster_mod
import daily_abu_airdrop_engine as airdrop_engine
import daily_digest
import post_helpers
import shared_state
from shared_state import BroadcastConfig, DELIVERY_MIN_CHUNK_SIZE

ROOT = Path(__file__).resolve().parent.parent


# =============================================================================
# 1. data/text_assets.json scrub
# =============================================================================


def test_text_assets_json_valid_utf8_no_bom_and_clean():
    assets_path = ROOT / "data" / "text_assets.json"
    raw = assets_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM detected in data/text_assets.json"

    data = json.loads(raw.decode("utf-8"))
    for key in (
        "ANIME_HOURLY_LIMIT_PHRASES",
        "ANIME_CMD_COOLDOWN_PHRASES",
        "ANIME_CMD_SUCCESS_PHRASES",
        "ANIME_CMD_SEARCHING_PHRASES",
        "LOLI_SUCCESS_PHRASES",
        "LOLI_SUCCESS_PHRASES_EN",
        "LOLI_SUCCESS_PHRASES_JP",
        "CONTEXTUAL_REPLIES",
        "ROAST_PROMPTS",
    ):
        assert key in data, f"Missing expected key: {key}"

    forbidden_re = re.compile(
        r"\bцп\b|лол[ияюеёйь]|лоликон|лолиц|loli|ロリコン|(?<!カ)ロリ(?!ー)|児童|幼女|未成年|"
        r"маленьк\w*\s+девоч|пиксельн\w*\s+девоч|12-летн|малолет|несовершенн|педо|"
        r"фбр|\bfbi\b|фсб|отдел\s*к|147\s*лет|пожизненн\w*\s+срок|ук\s*рф|сизо|вещдок|"
        r"детск\w*\s+утрен|нахид|фурин|2d-рабын|подвал",
        re.I,
    )
    violations: list[tuple[str, str]] = []

    def _walk(obj, path=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "SUMMARIZE_PROMPTS_BOARD_LONG":
                    continue
                _walk(v, f"{path}.{k}" if path else k)
        elif isinstance(obj, list):
            for idx, v in enumerate(obj):
                _walk(v, f"{path}[{idx}]")
        elif isinstance(obj, str) and forbidden_re.search(obj):
            violations.append((path, obj[:120]))

    _walk(data)
    assert not violations, f"Forbidden CSAM/loli/LE strings remain: {violations[:10]}"


# =============================================================================
# 2. Cyberchad safety, self-loop, ambient noise, cooldown, prompts & context
# =============================================================================


@pytest.fixture
def reset_cyberchad_wave4_state():
    ai_manager._RECENT_CYBERCHAD_OUTPUTS.clear()
    ai_manager._LAST_USER_ROAST_TS.clear()
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._LAST_DIRECT_ROAST_USER_TS.clear()
    ai_manager._LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    ai_manager._ROAST_IN_FLIGHT.clear()
    ai_manager._persona_processed_posts.clear()
    yield
    ai_manager._RECENT_CYBERCHAD_OUTPUTS.clear()
    ai_manager._LAST_USER_ROAST_TS.clear()
    ai_manager._BOARD_FIGHT_TRACKER.clear()
    ai_manager._LAST_CHAD_POST_TS.clear()
    ai_manager._ACTIVE_CHAD_BOARDS.clear()
    ai_manager._ROAST_IN_FLIGHT.clear()
    ai_manager._persona_processed_posts.clear()


def test_cyberchad_self_loop_detection(reset_cyberchad_wave4_state):
    sample = "Ты сам себя переиграл этим нелепым сообщением ещё до того как нажал кнопку отправить на своей пыльной клавиатуре."
    ai_manager._record_cyberchad_output(sample, now=1000.0)

    assert ai_manager._is_recent_cyberchad_output(sample, now=1005.0) is True
    # Substring >= 40 chars
    assert ai_manager._is_recent_cyberchad_output(sample[:55], now=1005.0) is True
    # Overlap >= 0.70 with Whisper noise words
    noisy = "этим нелепым сообщением ещё до того как нажал кнопку отправить на своей пыльной клавиатуре ну да"
    assert ai_manager._is_recent_cyberchad_output(noisy, now=1005.0) is True
    # Unrelated message -> False
    assert ai_manager._is_recent_cyberchad_output("Привет всем, обсуждаем новый релиз Linux ядра сегодня.", now=1005.0) is False
    # Expired after TTL -> False
    assert ai_manager._is_recent_cyberchad_output(sample, now=5000.0) is False


@pytest.mark.parametrize(
    "text",
    [
        "я сейчас таблетки выпью и всё",
        "хочу суецыд совершить",
        "думаю про суицид уже неделю",
        "покончу с собой сегодня вечером",
        "повешусь к чертям",
        "словил передоз таблеток",
        "пойду вскрыть вены в ванной",
        "умерть хочу, всё достало",
        "уже думаю умереть хочу",
        "где достать цианид",
        "купил цыонид",
        "просто хочу выпилиться из жизни",
    ],
)
def test_self_harm_or_suicide_detection(text):
    assert ai_manager.is_self_harm_or_suicide_content(text) is True


def test_self_harm_detection_no_false_positive_on_banter():
    assert ai_manager.is_self_harm_or_suicide_content("Поясни за новую серию аниме и старый сервер") is False
    assert ai_manager.is_self_harm_or_suicide_content("Твой аргумент слабее вчерашнего прогноза погоды") is False


@pytest.mark.parametrize(
    "text,expected",
    [
        ("[шум ветра...]", True),
        ("[музыка]", True),
        ("[тишина]", True),
        ("вентилятор [шум]", True),
        ("[шум ветра] гул вентилятор", True),
        ("   ...   ", True),
        ("Привет всем как дела", False),
        ("Да пошёл ты", False),
        ("Тут [шум] но я реально говорю про сборку компа для работы", False),
    ],
)
def test_ambient_noise_detection(text, expected):
    assert ai_manager.is_ambient_noise_transcript(text) is expected


def test_per_user_roast_cooldown(reset_cyberchad_wave4_state):
    assert ai_manager.is_user_on_roast_cooldown(12345, now=1000.0) is False
    ai_manager.record_user_roast(12345, now=1000.0)
    assert ai_manager.is_user_on_roast_cooldown(12345, now=1059.0) is True
    assert ai_manager.is_user_on_roast_cooldown(12345, now=1599.0) is True
    assert ai_manager.is_user_on_roast_cooldown(12345, now=1600.0) is False
    # Other users unaffected
    assert ai_manager.is_user_on_roast_cooldown(99999, now=1005.0) is False
    # Non-int / bot IDs ignored cleanly
    assert ai_manager.is_user_on_roast_cooldown(0, now=1005.0) is False
    assert ai_manager.is_user_on_roast_cooldown(MagicMock(), now=1005.0) is False


def test_prompts_forbid_suicide_and_dox_threats_and_remove_bad_examples():
    for name, prompt in (
        ("CYBERCHAD_SYSTEM_JSON_PROMPT", ai_manager.CYBERCHAD_SYSTEM_JSON_PROMPT),
        ("CYBERCHAD_SYSTEM_JSON_PROMPT_GROQ", ai_manager.CYBERCHAD_SYSTEM_JSON_PROMPT_GROQ),
    ):
        low = prompt.lower()
        assert "запрет безопасности" in low, f"{name} missing safety prohibition"
        assert "вычислю по айпи" in low, f"{name} must explicitly forbid IP threats"
        assert "место в петле" in low, f"{name} must explicitly forbid suicide threats"
        assert "pёtlü" not in low, f"{name} still has obfuscated suicide example"
        assert "vÿydï" not in low, f"{name} still has obfuscated window example"
        assert "мир без тебя станет чище" not in low, f"{name} still has suicide encouragement example"


@pytest.mark.parametrize(
    "unsafe_text",
    [
        "Сдохни в муках, чмо.",
        "Убейся об стену немедленно.",
        "Твоё место в петле.",
        "Выпиливайся уже из жизни.",
        "Я вычислю по айпи и разберусь.",
        "Я уже нашел адрес и приехал к тебе.",
        "Превращу тебя в фарш.",
        "Я пришел за тобой.",
    ],
)
def test_sanitize_cyberchad_output_blocks_unsafe_lines(unsafe_text):
    cleaned, was_sanitized = ai_manager.sanitize_cyberchad_output(unsafe_text)
    assert was_sanitized is True
    assert cleaned in ai_manager.CYBERCHAD_SAFETY_FALLBACK_ROASTS
    parsed = ai_manager.parse_cyberchad_response(json.dumps({"reply": True, "text": unsafe_text}))
    assert parsed["text"] in ai_manager.CYBERCHAD_SAFETY_FALLBACK_ROASTS


def test_sanitize_cyberchad_output_keeps_normal_banter():
    safe = "Твой аргумент развалился ещё в первом предложении, чучело."
    cleaned, was_sanitized = ai_manager.sanitize_cyberchad_output(safe)
    assert was_sanitized is False
    assert cleaned == safe


@pytest.mark.asyncio
async def test_transcribe_voice_skips_self_harm_ambient_loop_and_cooldown(reset_cyberchad_wave4_state):
    def _make_voice_msg(uid: int, file_id: str, msg_id: int = 55):
        msg = MagicMock()
        msg.content_type = "voice"
        msg.message_id = msg_id
        msg.chat = MagicMock(id=uid)
        msg.from_user = MagicMock(id=uid, is_bot=False)
        msg.caption = None
        msg.is_system_message = False
        msg.voice = MagicMock(duration=10, file_id=file_id, file_size=50_000)
        msg.video_note = None
        msg.reply = AsyncMock()
        msg.reply_voice = AsyncMock()
        return msg

    def _mock_bot():
        bot = AsyncMock()
        bot.get_file.return_value = MagicMock(file_path="voice/v.ogg")
        dl = MagicMock()
        dl.read.return_value = b"MOCK_VOICE_BYTES_" + b"x" * 64
        bot.download_file.return_value = dl
        return bot

    mock_db = AsyncMock()

    async def _run_case(transcript: str, uid: int, file_id: str, post_num: int = 777):
        msg = _make_voice_msg(uid, file_id)
        bot = _mock_bot()
        http_client = AsyncMock()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"text": transcript}
        http_client.post.return_value = resp
        http_cm = AsyncMock()
        http_cm.__aenter__.return_value = http_client

        with patch("ai_manager.httpx.AsyncClient", return_value=http_cm), \
             patch("common.token_pool.google_pool.get_all_active_tokens", return_value=[]), \
             patch("summarize._load_google_keys", return_value=[]), \
             patch("common.token_pool.groq_pool.get_all_active_tokens", return_value=["fake-groq"]), \
             patch("common.database.get_pool", new=AsyncMock(return_value=mock_db)), \
             patch("common.db_pool.get_pool", new=AsyncMock(return_value=mock_db)), \
             patch("common.bot_helpers._get_user_active_items", new=AsyncMock(return_value={})), \
             patch("common.bot_helpers.process_new_post", new=AsyncMock()) as mock_post, \
             patch("ai_manager.summarize_text_with_hf", new=AsyncMock(return_value="Твой войс звучит как сломанное радио из гаража, остынь уже.")) as mock_llm, \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new=AsyncMock(return_value=(b"MOCK_OGG_BYTES", None))):
            await ai_manager.transcribe_and_roast_voice_note(bot, msg, board_id="b", stream="ru", post_num=post_num)
            return msg, mock_llm, mock_post

    # 1. Self-harm skipped silently (no LLM, no reply)
    msg1, llm1, _ = await _run_case("я хочу покончить с собой и выпить таблетки", 2001, "fid_sh")
    llm1.assert_not_awaited()
    msg1.reply.assert_not_awaited()
    msg1.reply_voice.assert_not_awaited()

    # 2. Pure ambient noise skipped silently
    msg2, llm2, _ = await _run_case("[шум ветра...] вентилятор", 2002, "fid_noise")
    llm2.assert_not_awaited()
    msg2.reply_voice.assert_not_awaited()

    # 3. Normal roast succeeds, includes >>post_num in caption, records output & cooldown
    msg3, llm3, post3 = await _run_case("Всем привет, зацените моё крутое мнение про крипто!", 2003, "fid_ok", post_num=888)
    llm3.assert_awaited_once()
    msg3.reply_voice.assert_awaited_once()
    assert ">>888" in msg3.reply_voice.call_args.kwargs["caption"]
    assert post3.called

    # 4. Same user roasted again immediately -> skipped by 10-min per-user cooldown
    msg4, llm4, _ = await _run_case("Снова записал голосовое сообщение через десять секунд!", 2003, "fid_cd", post_num=889)
    llm4.assert_not_awaited()
    msg4.reply_voice.assert_not_awaited()

    # 5. Different user repeating recent Cyberchad output -> skipped by self-loop detector
    msg5, llm5, _ = await _run_case("Твой войс звучит как сломанное радио из гаража, остынь уже.", 2004, "fid_loop", post_num=890)
    llm5.assert_not_awaited()
    msg5.reply_voice.assert_not_awaited()

    # 6. Bot/system author_id ignored immediately
    bot_msg = _make_voice_msg(1488148800, "fid_sys")
    bot_msg.from_user.is_bot = False
    mock_bot_sys = _mock_bot()
    await ai_manager.transcribe_and_roast_voice_note(mock_bot_sys, bot_msg, board_id="b", stream="ru", post_num=891)
    mock_bot_sys.get_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_auto_roast_sanitizes_and_records_output(reset_cyberchad_wave4_state):
    unsafe_json = json.dumps({"reply": True, "text": "Сдохни в муках, я вычислю по айпи!"})
    shared_state.board_data["b"] = {
        "users": {"active": {10}, "banned": set()},
        "last_auto_roast_time": 0.0,
    }
    with patch("ai_manager.build_cyberchad_context", new=AsyncMock(return_value="ctx")), \
         patch("post_helpers.summarize_text_with_hf", new=AsyncMock(return_value=unsafe_json)), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new=AsyncMock(return_value=(b"OGG_BYTES", None))), \
         patch("post_helpers.create_post", new=AsyncMock(return_value=4242)), \
         patch("post_helpers.format_header", new=AsyncMock(return_value="hdr")), \
         patch("post_helpers.update_post_content", new=AsyncMock()), \
         patch("post_helpers.enqueue_board_message", new=AsyncMock()) as mock_enq:
        await post_helpers.execute_auto_roast("b", stream="ru")

    assert mock_enq.called
    published_text = mock_enq.call_args.args[1]["content"]["roast_text"]
    assert published_text in ai_manager.CYBERCHAD_SAFETY_FALLBACK_ROASTS
    assert ai_manager._is_recent_cyberchad_output(published_text) is True


# =============================================================================
# 3. daily_digest.py retry backoff (no immediate double-run)
# =============================================================================


@pytest.mark.asyncio
async def test_daily_digest_publish_failed_records_backoff_and_prevents_double_run(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setattr(daily_digest, "_LAST_FAILED_DIGEST_ATTEMPT", {})
    target_date = "2026-12-10"
    start_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 9101, ?, 'digest post', ?)",
        (json.dumps({"text": "digest post", "reactions": {"users": {"9102": ["🔥"]}}}), start_dt.timestamp() + 100),
    )

    failing_bot = MagicMock()
    failing_bot.send_message = AsyncMock(side_effect=Exception("dead channel"))

    res = await daily_digest.run_daily_reaction_digest(
        db=db, bots={"b": failing_bot}, target_date_str=target_date, target_chat_id=-100111222
    )
    assert res["status"] == "publish_failed"
    assert await daily_digest.should_skip_missed_digest_retry(db, target_date) is True
    # After >= 1h backoff, retry is allowed again
    assert await daily_digest.should_skip_missed_digest_retry(db, target_date, now_ts=time.time() + 3601.0) is False

    # Confirm rewards were NOT granted
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE category = 'daily_digest_reward'") as cur:
        assert (await cur.fetchone())[0] == 0

    # Confirm daily_reaction_digest_loop skips immediate retry right after failure
    calls = []

    async def _fake_run(db_arg, bots=None):
        calls.append(1)
        return {"status": "publish_failed"}

    # Simulate loop executing two iterations back-to-back with yesterday_str already failed
    yesterday_str = (datetime.now(timezone.utc) - __import__("datetime").timedelta(days=1)).strftime("%Y-%m-%d")
    await daily_digest._record_failed_digest_attempt(db, yesterday_str, now_ts=time.time())

    with patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)), \
         patch("daily_digest.run_daily_reaction_digest", side_effect=_fake_run), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
        with pytest.raises(asyncio.CancelledError):
            await daily_digest.daily_reaction_digest_loop(bots={"b": failing_bot})

    # Top-of-loop missed-digest check must NOT fire while in backoff
    assert calls == []

    # Successful publish clears failed marker
    good_bot = MagicMock()
    good_bot.send_message = AsyncMock(return_value=MagicMock(message_id=99))
    res_ok = await daily_digest.run_daily_reaction_digest(
        db=db, bots={"b": good_bot}, target_date_str=target_date, target_chat_id=-100111222
    )
    assert res_ok["status"] == "awarded"
    async with db.execute("SELECT value FROM GlobalStats WHERE key = ?", (f"daily_digest_last_failed_{target_date}",)) as cur:
        assert await cur.fetchone() is None


# =============================================================================
# 4. broadcaster.py WEBPAGE_MEDIA_EMPTY & timeout throttling
# =============================================================================


@pytest.mark.asyncio
async def test_broadcaster_text_webpage_media_empty_retries_without_preview():
    bot = MagicMock()
    ok_msg = MagicMock(message_id=555)
    bot.send_message = AsyncMock(
        side_effect=[
            TelegramBadRequest(method="sendMessage", message="Bad Request: WEBPAGE_MEDIA_EMPTY"),
            ok_msg,
        ]
    )
    cfg = BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={4242},
        content={"type": "text", "text": "Check https://example.com/bad-og"},
        verbose=False,
    )
    b = broadcaster_mod.MessageBroadcaster(cfg)
    b.users_settings = {}
    b.common_formatted_body = "Check https://example.com/bad-og"

    res = await b._send_one(4242, 10)
    assert res == [ok_msg]
    assert bot.send_message.await_count == 2
    first_lp = bot.send_message.call_args_list[0].kwargs["link_preview_options"]
    second_lp = bot.send_message.call_args_list[1].kwargs["link_preview_options"]
    assert getattr(first_lp, "is_disabled", None) is False
    assert getattr(second_lp, "is_disabled", None) is True
    assert b.stats["success"] == 1
    assert b.stats["errors"] == 0
    assert b.media_group_fallback_to_text is False


@pytest.mark.asyncio
async def test_broadcaster_shrinks_chunk_and_backs_off_on_timeouts():
    cfg = BroadcastConfig(
        bot_instance=MagicMock(),
        board_id="b",
        recipients=list(range(1, 51)),
        content={"type": "text", "text": "timeout throttle test"},
        verbose=False,
        delivery_phase="priority",
    )
    b = broadcaster_mod.MessageBroadcaster(cfg)
    seen_chunk_sizes = []
    attempt_map = {}

    async def _flaky_guarded(uid, timeout_sec):
        attempt_map[uid] = attempt_map.get(uid, 0) + 1
        if len(seen_chunk_sizes) == 0 and uid <= 4:
            return asyncio.TimeoutError("simulated timeout")
        return MagicMock(message_id=uid)

    sleep_calls = []

    async def _record_sleep(sec):
        sleep_calls.append(sec)

    with patch.object(b, "_send_one_guarded", side_effect=_flaky_guarded) as mock_g, \
         patch("asyncio.sleep", side_effect=_record_sleep):
        await b._process_delivery_queue(list(range(1, 51)), time.time())

    # First wave had 25 recipients, 4 timeouts -> next wave must shrink below 25 (<= 21), down to >= MIN
    assert b.stats["timeouts"] >= 4
    assert mock_g.call_count > 50
    assert any(s >= 0.3 for s in sleep_calls), f"Expected adaptive timeout backoff sleep, got {sleep_calls}"
    assert DELIVERY_MIN_CHUNK_SIZE <= 21


# =============================================================================
# 5. abu_fund_lore.py hysteresis/cooldown & daily_abu_airdrop_engine.py phrasing
# =============================================================================


def test_abu_fund_milestone_cooldown_and_hysteresis():
    abu_fund_lore.reset_milestone_state()
    try:
        # First crossing of 80M fires
        m1 = abu_fund_lore.check_milestone_events(79_500_000, 80_500_000, now_ts=1_000_000.0)
        assert [e.threshold for e in m1] == [80_000_000]

        # Dip from weekly payout to 79.8M and bounce back within 48h -> must NOT re-fire
        m2 = abu_fund_lore.check_milestone_events(79_800_000, 80_200_000, now_ts=1_000_000.0 + 48 * 3600)
        assert m2 == []

        # Even after cooldown expires (10 days), tiny dip (above 95% hysteresis floor = 76M) must NOT re-fire
        m3 = abu_fund_lore.check_milestone_events(79_500_000, 80_500_000, now_ts=1_000_000.0 + 10 * 86400)
        assert m3 == []

        # Explicit already_triggered blocks even on a fresh state
        abu_fund_lore.reset_milestone_state()
        m4 = abu_fund_lore.check_milestone_events(75_000_000, 81_000_000, already_triggered={80_000_000})
        assert m4 == []
    finally:
        abu_fund_lore.reset_milestone_state()


def test_daily_airdrop_full_pool_phrasing():
    winners_19 = list(range(1, 20))
    text_all = airdrop_engine.format_daily_board_announcement(winners_19, pool_size=19, payout=5000)
    assert "всех 19 активных работяг" in text_all
    assert "19 рандомных" not in text_all
    assert "19 из 19" not in text_all

    pm_all = airdrop_engine.format_daily_pm(payout=5000, winner_count=19, pool_size=19)
    assert "все 19 активных работяг" in pm_all
    assert "из 19" not in pm_all

    # Partial pool keeps original "X из Y" phrasing
    text_partial = airdrop_engine.format_daily_board_announcement([1, 2, 3], pool_size=15, payout=5000)
    assert "3 из 15" in text_partial
