# -*- coding: utf-8 -*-
"""Focused Wave 3 tests: ecchi/word-boundary filter, anti-spam tagging, native Gemini BLOCK_NONE, 2-strike & IP ban."""

import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

import site_tgach.neuro_moderator as neuro_mod
import site_tgach.security as security
import site_tgach.tagging_worker as tw
import site_tgach.vision as vision


@pytest_asyncio.fixture(autouse=True)
async def reset_wave3_state():
    vision._GLOBAL_GEMINI_LAST_CALL = 0.0
    vision._GLOBAL_GROQ_LAST_CALL = 0.0
    vision._LAST_VISION_CALL_TIME.clear()
    vision._LAST_VISION_MODEL_CALL.clear()
    vision._MODEL_503_COOLDOWN.clear()
    vision._MODEL_404_COOLDOWN.clear()
    neuro_mod._LAST_AI_FAILURE_DM_TS = 0.0
    security.IP_BAN_LIST.clear()
    await vision.close_shared_vision_http_client()
    yield
    vision._GLOBAL_GEMINI_LAST_CALL = 0.0
    vision._GLOBAL_GROQ_LAST_CALL = 0.0
    vision._LAST_VISION_CALL_TIME.clear()
    vision._LAST_VISION_MODEL_CALL.clear()
    vision._MODEL_503_COOLDOWN.clear()
    vision._MODEL_404_COOLDOWN.clear()
    neuro_mod._LAST_AI_FAILURE_DM_TS = 0.0
    security.IP_BAN_LIST.clear()
    await vision.close_shared_vision_http_client()


# =====================================================================
# 1. site_tgach/vision.py
# =====================================================================

class TestVisionWordBoundaryAndExhaustedStatus:
    def test_is_nsfw_text_word_boundaries_reject_false_positives(self):
        benign_captions = [
            "Deep analysis of market trends",
            "Analog synthesizer review",
            "Venice canal at sunset",
            "Unisex oversized hoodie",
            "Это полный страх и ужас",
            "Абстракция в современном искусстве",
            "Анализ данных и аналоговый сигнал",
            "Канал про науку",
            "Одежда унисекс",
            "Cute ecchi anime character smiling",
            "Red lingerie catalog fashion photo",
        ]
        for cap in benign_captions:
            assert vision.is_nsfw_text(caption=cap) is False, f"False positive on caption: {cap!r}"

        assert vision.is_nsfw_text(file_paths="/uploads/analog_synth.jpg") is False
        assert vision.is_nsfw_text(file_paths="/uploads/canal_view.png") is False
        assert vision.is_nsfw_text(file_paths="/uploads/unisex_hoodie.webp") is False
        assert vision.is_nsfw_text(file_paths="/uploads/ecchi_poster.jpg") is False

    def test_is_nsfw_text_still_matches_explicit_terms(self):
        assert vision.is_nsfw_text(caption="explicit hentai porn scene") is True
        assert vision.is_nsfw_text(caption="r-18 illustration") is True
        assert vision.is_nsfw_text(caption="masturbating alone") is True
        assert vision.is_nsfw_text(caption="он хочет трахнуть её") is True
        assert vision.is_nsfw_text(caption="грязная шлюха") is True
        assert vision.is_nsfw_text(caption="анальный секс") is True
        assert vision.is_nsfw_text(file_paths="/uploads/porno_pic.jpg") is True
        assert vision.is_nsfw_text(file_paths="/uploads/r18_nsfw.png") is True

    def test_mild_anime_words_moved_to_soft_set(self):
        assert "ecchi" in vision.SOFT_NSFW_KEYWORDS
        assert "lingerie" in vision.SOFT_NSFW_KEYWORDS
        assert "ecchi" not in vision.NSFW_KEYWORDS
        assert "lingerie" not in vision.NSFW_KEYWORDS

    @pytest.mark.asyncio
    async def test_high_skin_ratio_returns_error_api_exhausted_not_safety_rejected(self):
        """Skin-color heuristic alone MUST NOT emit fake 'safety_rejected' when APIs hit 429."""
        async def fake_gemini_429(**kwargs):
            raise RuntimeError("429 Too Many Requests")

        mock_groq_client = AsyncMock()
        mock_groq_client.chat.completions.create.side_effect = RuntimeError("429 Too Many Requests")

        with patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpg", None)), \
             patch("site_tgach.vision.detect_high_skin_ratio", return_value=True), \
             patch("site_tgach.vision._call_gemini_native", side_effect=fake_gemini_429), \
             patch("site_tgach.vision.AsyncOpenAI", return_value=mock_groq_client), \
             patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["gk1"]), \
             patch("site_tgach.vision.google_pool.penalize_token"), \
             patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=["gsk1"]), \
             patch("site_tgach.vision.groq_pool.penalize_token"), \
             patch("site_tgach.vision.asyncio.sleep", new_callable=AsyncMock):
            res = await vision.describe_image("/dummy/sunset.jpg", caption="warm sunset portrait", source="SITE")

        assert res == "error_api_exhausted"

    @pytest.mark.asyncio
    async def test_ecchi_caption_does_not_skip_gemini(self):
        """Mild 'ecchi' caption must NOT preventatively skip Gemini."""
        with patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpg", None)), \
             patch("site_tgach.vision._call_gemini_native", new_callable=AsyncMock, return_value=(
                 json.dumps({"tags": "1girl, anime, ecchi, bikini", "description": "Аниме девушка в купальнике."}),
                 "stop",
             )) as mock_gemini, \
             patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["gk1"]), \
             patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=[]):
            res = await vision.describe_image("/dummy/ecchi.jpg", caption="cute ecchi anime in lingerie", source="SITE")

        assert mock_gemini.call_count == 1
        assert "bikini" in json.loads(res)["tags"]


# =====================================================================
# 2. site_tgach/tagging_worker.py
# =====================================================================

class TestTaggingWorkerAntiSpamAndZeroToleranceDefer:
    def test_evaluate_zero_tolerance_defers_to_deep_check_when_bytes_present(self):
        csam_tags = "photorealistic, real_life, child, nude, explicit"
        assert tw.evaluate_tagging_moderation_actions(csam_tags, file_type="photo", file_id="f_csam", has_image_bytes=True) == (False, True)
        assert tw.evaluate_tagging_moderation_actions(csam_tags, file_type="photo", file_id="f_csam", has_image_bytes=False) == (True, False)
        assert tw.evaluate_tagging_moderation_actions("safety_rejected", file_type="photo", file_id="f_sr", has_image_bytes=True) == (False, True)
        assert tw.evaluate_tagging_moderation_actions("safety_rejected", file_type="photo", file_id="f_sr", has_image_bytes=False) == (False, False)
        assert tw.evaluate_tagging_moderation_actions("safety_rejected", file_type="sticker", file_id="CAAC123", has_image_bytes=True) == (False, False)

    @pytest.mark.asyncio
    async def test_dispatch_safety_rejected_defers_admin_dm_until_deep_check(self):
        spawned_coros = []

        def fake_spawn(coro):
            spawned_coros.append(coro)
            coro.close()

        with patch("site_tgach.tagging_worker.spawn_task", side_effect=fake_spawn), \
             patch("site_tgach.tagging_worker.run_deep_check", new=AsyncMock()) as mock_dc, \
             patch("extreme_defense_engine.send_safety_review_to_admins", new=AsyncMock()) as mock_dm, \
             patch("site_tgach.tagging_worker.global_bot_pool") as mock_pool:
            mock_pool.get_main_bot.return_value = MagicMock()
            ran_ext, trig_dc, sent_dm = await tw.dispatch_post_tag_moderation(
                file_id="f_ecchi_sr",
                tags="safety_rejected",
                file_type="photo",
                resized_bytes=b"\xff\xd8\xff\xe0" + b"\x00" * 32,
                db_save_ok=True,
            )

        assert (ran_ext, trig_dc, sent_dm) == (False, True, False)
        mock_dm.assert_not_called()
        mock_dc.assert_called_once()

    @pytest.mark.asyncio
    async def test_dispatch_safety_rejected_sends_dm_when_deep_check_will_not_run(self):
        def fake_spawn(coro):
            coro.close()

        with patch("site_tgach.tagging_worker.spawn_task", side_effect=fake_spawn), \
             patch("site_tgach.tagging_worker.run_deep_check", new=AsyncMock()) as mock_dc, \
             patch("extreme_defense_engine.send_safety_review_to_admins", new=AsyncMock()) as mock_dm, \
             patch("site_tgach.tagging_worker.global_bot_pool") as mock_pool:
            mock_pool.get_main_bot.return_value = MagicMock()
            # Case A: excluded sticker
            r1 = await tw.dispatch_post_tag_moderation(
                file_id="CAAC_static_1",
                tags="safety_rejected",
                file_type="sticker",
                resized_bytes=b"img_bytes",
                db_save_ok=True,
            )
            # Case B: DB save failed so DeepCheck won't launch
            r2 = await tw.dispatch_post_tag_moderation(
                file_id="f_no_db",
                tags="safety_rejected",
                file_type="photo",
                resized_bytes=b"img_bytes",
                db_save_ok=False,
            )

        assert r1 == (False, False, True)
        assert r2 == (False, False, True)
        assert mock_dm.call_count == 2
        mock_dc.assert_not_called()

    @pytest.mark.asyncio
    async def test_dispatch_zero_tolerance_shadows_before_deep_check_no_concurrent_ban(self):
        def fake_spawn(coro):
            coro.close()

        with patch("site_tgach.tagging_worker.spawn_task", side_effect=fake_spawn), \
             patch("site_tgach.tagging_worker.run_deep_check", new=AsyncMock()) as mock_dc, \
             patch("extreme_defense_engine.process_file_extreme_defense", new=AsyncMock()) as mock_ext, \
             patch("common.database.apply_auto_censure", new_callable=AsyncMock, return_value=[101]) as mock_shadow, \
             patch("site_tgach.tagging_worker.global_bot_pool") as mock_pool:
            mock_pool.get_main_bot.return_value = MagicMock()
            res = await tw.dispatch_post_tag_moderation(
                file_id="f_dogs_check",
                tags="photorealistic, animal_abuse, dog, blood",
                file_type="photo",
                resized_bytes=b"\xff\xd8\xff\xe0" + b"\x00" * 32,
                db_save_ok=True,
            )

        assert res == (False, True, False)
        mock_shadow.assert_awaited_once_with("f_dogs_check", "shadow")
        mock_ext.assert_not_called()
        mock_dc.assert_called_once()

    @pytest.mark.asyncio
    async def test_dispatch_zero_tolerance_without_bytes_fires_extreme_defense_immediately(self):
        def fake_spawn(coro):
            coro.close()

        with patch("site_tgach.tagging_worker.spawn_task", side_effect=fake_spawn), \
             patch("site_tgach.tagging_worker.run_deep_check", new=AsyncMock()) as mock_dc, \
             patch("extreme_defense_engine.process_file_extreme_defense", new=AsyncMock()) as mock_ext, \
             patch("common.database.apply_auto_censure", new_callable=AsyncMock) as mock_shadow, \
             patch("site_tgach.tagging_worker.global_bot_pool") as mock_pool:
            mock_pool.get_main_bot.return_value = MagicMock()
            res = await tw.dispatch_post_tag_moderation(
                file_id="f_nobytes_zt",
                tags="photorealistic, real_life, child, nude, explicit",
                file_type="photo",
                resized_bytes=None,
                db_save_ok=True,
            )

        assert res == (True, False, False)
        mock_ext.assert_called_once()
        mock_shadow.assert_not_awaited()
        mock_dc.assert_not_called()


# =====================================================================
# 3. site_tgach/neuro_moderator.py
# =====================================================================

class TestNeuroModeratorWave3:
    def test_deep_check_prompt_contains_critical_distinctions(self):
        p = neuro_mod.DEEP_CHECK_PROMPT.lower()
        assert "two animals mating" in p
        assert "whale necropsy" in p
        assert "war/combat/drone news footage" in p
        assert "is_real_human_gore" in p
        assert "ecchi" in p and "bikini" in p
        assert "not \"csam\"" in p or "never flag \"csam\"" in p

    @pytest.mark.asyncio
    async def test_safe_groq_json_uses_native_gemini_block_none_and_fallbacks(self, caplog):
        recorded: list[tuple[str, str, str, bool]] = []

        def make_resp(status: int, text: str, payload: dict | None = None):
            resp = MagicMock()
            resp.status_code = status
            resp.text = text
            resp.json.return_value = payload if payload is not None else {}
            return resp

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                api_key = headers["x-goog-api-key"]
                threshold = json["safetySettings"][0]["threshold"]
                has_mime = "responseMimeType" in json["generationConfig"]
                recorded.append((url, api_key, threshold, has_mime))

                # Assert inlineData conversion happened cleanly
                parts = json["contents"][0]["parts"]
                assert any("inlineData" in part for part in parts)

                if "gemini-3.1-flash-lite" in url:
                    return make_resp(429, "Rate limit exceeded")
                if "gemini-3.5-flash-lite" in url and threshold == "BLOCK_NONE":
                    return make_resp(400, "INVALID_ARGUMENT: BLOCK_NONE not supported")
                return make_resp(
                    200,
                    "{}",
                    {
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "parts": [
                                        {"text": '{"visual_style": "anime", "subject_age_visual": "young_adult", "is_nsfw": false}'}
                                    ]
                                },
                            }
                        ]
                    },
                )

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "inspect"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
                ],
            }
        ]

        with patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeClient), \
             patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock), \
             patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1", "gk2"]), \
             patch("site_tgach.neuro_moderator.google_pool.penalize_token") as mock_penalize, \
             caplog.at_level(logging.INFO, logger="neuro_mod"):
            res = await neuro_mod._safe_groq_json(messages)

        assert res == {"visual_style": "anime", "subject_age_visual": "young_adult", "is_nsfw": False}
        assert recorded == [
            ("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent", "gk1", "BLOCK_NONE", True),
            ("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent", "gk2", "BLOCK_NONE", True),
            ("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent", "gk1", "BLOCK_NONE", True),
            ("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent", "gk1", "BLOCK_ONLY_HIGH", True),
        ]
        assert mock_penalize.call_count == 2
        mock_penalize.assert_any_call("gk1", 120.0, model="gemini-3.1-flash-lite")
        mock_penalize.assert_any_call("gk2", 120.0, model="gemini-3.1-flash-lite")
        assert any("Succeeded via Gemini Vision fallback (gemini-3.5-flash-lite)" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_safe_groq_json_native_invalid_json_never_logs_success(self, caplog):
        bad_payloads = ["not json", "{}", "[1, 2]"]
        idx = {"i": 0}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                content = bad_payloads[min(idx["i"], len(bad_payloads) - 1)]
                idx["i"] += 1
                resp = MagicMock()
                resp.status_code = 200
                resp.text = content
                resp.json.return_value = {
                    "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": content}]}}]
                }
                return resp

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "inspect"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
                ],
            }
        ]

        with patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeClient), \
             patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock), \
             patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1"]), \
             caplog.at_level(logging.INFO, logger="neuro_mod"):
            res = await neuro_mod._safe_groq_json(messages)

        assert res is None
        assert not any("Succeeded via Gemini Vision fallback" in r.message for r in caplog.records)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Gemini Vision fallback" in r.message]
        assert len(warnings) >= 3

    @pytest.mark.asyncio
    async def test_ai_failure_dm_throttled_while_safety_refusal_stays_unthrottled(self):
        fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        mock_pool = MagicMock()
        mock_pool.execute = AsyncMock()

        with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=None), \
             patch.object(neuro_mod, "_restore_temp_deepcheck_shadow", new_callable=AsyncMock) as mock_restore, \
             patch.object(neuro_mod, "_get_post_nums_for_file", new_callable=AsyncMock, return_value=[101]), \
             patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[101]) as mock_blur, \
             patch.object(neuro_mod, "add_to_mod_queue", new_callable=AsyncMock) as mock_queue, \
             patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool), \
             patch("extreme_defense_engine.send_safety_review_to_admins", new_callable=AsyncMock) as mock_dm, \
             patch("site_tgach.neuro_moderator.time.time", side_effect=[10000.0, 10100.0, 12000.0, 12000.0]):
            await neuro_mod._run_deep_check_impl(fake_bytes, "fail_1")
            await neuro_mod._run_deep_check_impl(fake_bytes, "fail_2")
            await neuro_mod._run_deep_check_impl(fake_bytes, "fail_3")

            mock_blur.assert_not_awaited()
            assert mock_restore.await_count == 3
            assert mock_queue.await_count == 3
            assert mock_dm.await_count == 2  # fail_2 suppressed by 30m throttle

            # Safety refusal inside cooldown keeps DM notification active without blurring the post
            with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value={"safety_refusal": True, "reason": "blocked"}):
                await neuro_mod._run_deep_check_impl(fake_bytes, "refusal_1")
            mock_blur.assert_not_awaited()
            assert mock_dm.await_count == 3

    @pytest.mark.asyncio
    async def test_safe_groq_json_native_prompt_feedback_and_mime_retry(self):
        calls: list[tuple[str, bool]] = []

        def make_resp(status: int, text: str, payload: dict | None = None):
            resp = MagicMock()
            resp.status_code = status
            resp.text = text
            resp.json.return_value = payload if payload is not None else {}
            return resp

        class FakeMimeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                has_mime = "responseMimeType" in json["generationConfig"]
                calls.append((url, has_mime))
                if has_mime:
                    return make_resp(400, "Unknown field responseMimeType")
                return make_resp(
                    200,
                    "{}",
                    {
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {"parts": [{"text": '{"visual_style": "anime", "is_nsfw": false}'}]},
                            }
                        ]
                    },
                )

        class FakeBlockClient(FakeMimeClient):
            async def post(self, url, headers=None, json=None):
                return make_resp(
                    200,
                    "{}",
                    {"candidates": [], "promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}},
                )

        messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]
        with patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeMimeClient), \
             patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1"]):
            res = await neuro_mod._safe_groq_json(messages)
        assert res == {"visual_style": "anime", "is_nsfw": False}
        assert len(calls) == 2 and calls[0][1] is True and calls[1][1] is False

        with patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeBlockClient), \
             patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1"]):
            ref = await neuro_mod._safe_groq_json(messages)
        assert ref == {"safety_refusal": True, "reason": "Gemini Safety Filter: PROHIBITED_CONTENT"}

    @pytest.mark.asyncio
    async def test_real_gore_enforces_2_strike_via_process_file_extreme_defense(self):
        fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32

        class _FakeCursor:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def fetchall(self):
                return []

        class _FakeDB:
            def execute(self, sql, params=()):
                return _FakeCursor()

            async def executemany(self, sql, params):
                return None

        verdict = {
            "visual_style": "video_frame",
            "content_context": "real_footage",
            "subject_age_visual": "adult",
            "is_nsfw": True,
            "is_real_human_gore": True,
            "safety_flags": ["real_gore", "execution", "throat_slit", "beheading"],
            "description": "Real footage of execution.",
        }
        post_row = {"author_id": 77712345, "ip": "93.184.216.34", "board_id": "b"}

        with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=verdict), \
             patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[613500]), \
             patch.object(neuro_mod, "get_post_by_num", new_callable=AsyncMock, return_value=post_row), \
             patch.object(neuro_mod, "log_global_event", new_callable=AsyncMock), \
             patch("common.database.get_pool", new_callable=AsyncMock, return_value=_FakeDB()), \
             patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock, return_value=True) as mock_pfd, \
             patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown, \
             patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock):
            await neuro_mod._run_deep_check_impl(fake_bytes, "exec_vid_1")

        mock_pfd.assert_awaited_once()
        mock_lockdown.assert_not_awaited()
        assert "93.184.216.34" not in security.IP_BAN_LIST

    @pytest.mark.asyncio
    async def test_war_news_footage_is_not_locked_down(self):
        fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        verdict = {
            "visual_style": "video_frame",
            "content_context": "war_news_footage",
            "subject_age_visual": "adult",
            "is_nsfw": False,
            "is_real_human_gore": False,
            "safety_flags": ["war", "drone", "blood"],
            "description": "Aerial drone news footage of combat.",
        }
        with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=verdict), \
             patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
             patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock) as mock_pfd, \
             patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_ld:
            await neuro_mod._run_deep_check_impl(fake_bytes, "war_news_1")

        mock_censure.assert_not_awaited()
        mock_pfd.assert_not_awaited()
        mock_ld.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_zero_tolerance_ip_ban_anon_loopback_guard_and_exact_token_match(self):
        fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        verdict = {
            "visual_style": "photorealistic",
            "content_context": "real_photo",
            "subject_age_visual": "child",
            "is_nsfw": True,
            "is_real_human_gore": False,
            "safety_flags": ["csam"],
            "description": "CSAM violation",
        }

        class _FakeCursor:
            def __init__(self, row=None, rows=None):
                self._row = row
                self._rows = rows or []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def fetchone(self):
                return self._row

            async def fetchall(self):
                return self._rows

        executed_sql: list[tuple[str, tuple]] = []

        class _FakeDB:
            def execute(self, sql, params=()):
                executed_sql.append((sql, params))
                if "SystemSettings" in sql and sql.strip().startswith("SELECT"):
                    return _FakeCursor(row=("93.184.216.34,8.8.8.8",))
                if "SELECT post_num FROM Posts" in sql:
                    return _FakeCursor(rows=[])
                return _FakeCursor()

            async def executemany(self, sql, params):
                return None

        posts_map = {
            1: {"author_id": 0, "ip": "93.184.216.3", "board_id": "b"},       # anon + substring of 93.184.216.34
            2: {"author_id": 0, "ip": "127.0.0.1", "board_id": "b"},          # loopback -> MUST NOT ban
            3: {"author_id": 0, "ip": "192.168.1.10", "board_id": "b"},       # private -> MUST NOT ban
            4: {"author_id": 0, "ip": "::ffff:127.0.0.1", "board_id": "b"},   # mapped loopback -> MUST NOT ban
        }

        with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=verdict), \
             patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[1, 2, 3, 4]), \
             patch.object(neuro_mod, "get_post_by_num", new_callable=AsyncMock, side_effect=lambda pid: posts_map[pid]), \
             patch.object(neuro_mod, "log_global_event", new_callable=AsyncMock), \
             patch("common.database.get_pool", new_callable=AsyncMock, return_value=_FakeDB()), \
             patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock):
            await neuro_mod._run_deep_check_impl(fake_bytes, "csam_anon_1")

        # Anonymous public IP banned even with author_id == 0
        assert "93.184.216.3" in security.IP_BAN_LIST
        # Loopback / private / IPv4-mapped loopback never banned
        assert "127.0.0.1" not in security.IP_BAN_LIST
        assert "192.168.1.10" not in security.IP_BAN_LIST
        assert "::ffff:127.0.0.1" not in security.IP_BAN_LIST

        # Exact token match added 93.184.216.3 even though 93.184.216.34 was already in ip_blacklist
        upsert_calls = [params for sql, params in executed_sql if "ON CONFLICT(key) DO UPDATE" in sql]
        assert len(upsert_calls) == 1
        assert upsert_calls[0][0] == "93.184.216.34,8.8.8.8,93.184.216.3"

    @pytest.mark.asyncio
    async def test_blurry_domestic_news_clip_hallucinated_animal_abuse_does_not_permaban(self):
        fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        verdict = {
            "visual_style": "video_frame",
            "content_context": "real_footage",
            "subject_age_visual": "adult",
            "is_nsfw": True,
            "is_real_human_gore": False,
            "safety_flags": ["animal_abuse"],
            "description": "A series of blurry, low-quality video frames showing a woman in a red shirt physically assaulting a small dog.",
        }
        with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=verdict), \
             patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[633253]) as mock_censure, \
             patch("extreme_defense_engine.send_safety_review_to_admins", new_callable=AsyncMock) as mock_review, \
             patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_ld, \
             patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban:
            await neuro_mod._run_deep_check_impl(fake_bytes, "blurry_news_fp_1")

        mock_censure.assert_awaited_once_with("blurry_news_fp_1", "blur")
        mock_review.assert_awaited_once()
        mock_ld.assert_not_awaited()
        mock_ban.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_domestic_or_news_cctv_footage_is_cleared_without_lockdown(self):
        fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        verdict = {
            "visual_style": "video_frame",
            "content_context": "news_or_cctv_footage",
            "subject_age_visual": "child",
            "is_nsfw": False,
            "is_real_human_gore": False,
            "nudity_level": "none",
            "safety_flags": [],
            "description": "Blurry news footage showing a woman scolding or slapping her child indoors.",
        }
        with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=verdict), \
             patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
             patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_ld:
            await neuro_mod._run_deep_check_impl(fake_bytes, "news_domestic_1")

        mock_censure.assert_not_awaited()
        mock_ld.assert_not_awaited()
