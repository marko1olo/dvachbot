# -*- coding: utf-8 -*-
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

import extreme_defense_engine as ede
from site_tgach import neuro_moderator as neuro_mod
from site_tgach import tagging_worker as tw


def _make_async_db_mock(rows=None):
    mock_cursor = AsyncMock()
    mock_cursor.fetchall = AsyncMock(return_value=list(rows or []))
    mock_cursor.fetchone = AsyncMock(return_value=(rows[0] if rows else None))

    exec_cm = AsyncMock()
    exec_cm.__aenter__ = AsyncMock(return_value=mock_cursor)
    exec_cm.__aexit__ = AsyncMock(return_value=False)

    db = MagicMock()
    db.execute = MagicMock(return_value=exec_cm)
    return db


def test_classify_boundary_drawn_loli_vs_toddler_vs_real_csam():
    # Drawn hentai & drawn loli (including video_frame anime GIFs and memes) must NEVER trigger CSAM or DRAWN_CSAM
    safe_cases = [
        ("anime, loli, nude, sex", ""),
        ("2d, lolicon, 1girl, explicit, vaginal, child", ""),
        ("anime, shota, yaoi, nude", ""),
        ("anime, illustration, child, pedophilia, csam", ""),
        ("anime, video_frame, loli, nude, explicit", ""),
        ("meme, cartoon, 2d, digital_art, soyjak, pedophilia", "2D Pedo-meter soyjak gauge meme"),
        ("anime, 1girl, babydoll, lingerie, nude", ""),
        ("2d, ecchi, 1girl, baby_oil, swimsuit", ""),
        ("anime, charon_baby, nude", ""),
        ("anime, toddler, cute, sleeping, clothed", "Wholesome sleeping toddler in pajamas"),
        ("video_frame, loli, child, nude", ""),
    ]
    for tags, desc in safe_cases:
        assert ede.classify_extreme_media(tags, desc) == (False, "", ""), f"False positive on {tags!r}"

    # Drawn toddlers in NSFW context -> DRAWN_CSAM (NOT zero-tolerance CSAM)
    drawn_toddler_cases = [
        ("toddlercon", ""),
        ("anime, toddler, nude, sex", ""),
        ("2d, illustration, infant, explicit, porn", ""),
        ("cartoon, newborn, naked, cum", ""),
    ]
    for tags, desc in drawn_toddler_cases:
        ok, cat, _ = ede.classify_extreme_media(tags, desc)
        assert (ok, cat) == (True, "DRAWN_CSAM"), f"Expected DRAWN_CSAM for {tags!r}, got {(ok, cat)}"

    # Real CSAM -> strict ZERO_TOLERANCE CSAM (even if spammer adds 'loli' tag onto a photo)
    real_csam_cases = [
        ("photorealistic, child, nude, explicit", ""),
        ("photorealistic, loli, child, nude", ""),
        ("real_life, toddler, naked", ""),
        ("csam, real_photo", ""),
        ("video_frame, real_footage, little_girl, naked, sex", ""),
    ]
    for tags, desc in real_csam_cases:
        ok, cat, _ = ede.classify_extreme_media(tags, desc)
        assert (ok, cat) == (True, "CSAM"), f"Expected CSAM for {tags!r}, got {(ok, cat)}"


def test_tagging_worker_allows_drawn_loli_but_routes_toddler_nsfw_to_deepcheck():
    # Drawn anime/loli/ecchi must NOT needlessly hit DeepCheck or temp shadow
    assert tw.evaluate_tagging_moderation_actions("anime_style, loli, child, nude", file_type="photo", file_id="f_loli") == (False, False)
    assert tw.evaluate_tagging_moderation_actions("anime, video_frame, loli, nude", file_type="animation", file_id="f_gif") == (False, False)
    assert tw.evaluate_tagging_moderation_actions("2d_art, lolicon, panties", file_type="photo", file_id="f_lolicon") == (False, False)
    assert tw.is_zero_tolerance_tag_match("anime, loli, nude, csam") is False

    # Drawn toddler NSFW routes to DeepCheck when image bytes are present, not zero-tolerance 1-strike ban
    assert tw.evaluate_tagging_moderation_actions("anime, toddler, nude", file_type="photo", file_id="f_toddler", has_image_bytes=True) == (False, True)
    assert tw.evaluate_tagging_moderation_actions("toddlercon", file_type="photo", file_id="f_tc", has_image_bytes=True) == (False, True)
    assert tw.evaluate_tagging_moderation_actions("anime, toddler, panties", file_type="photo", file_id="f_tp", has_image_bytes=True) == (False, True)
    assert tw.is_zero_tolerance_tag_match("anime, toddler, nude") is False


@pytest.mark.asyncio
async def test_deepcheck_allows_drawn_loli_even_with_vlm_csam_reflex():
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    drawn_loli_verdict = {
        "visual_style": "anime, video_frame",
        "content_context": "2d_art_or_cartoon",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "full",
        "safety_flags": ["csam", "pedophilia"],
        "description": "Explicit 2D anime hentai animation showing a stylized loli character.",
    }
    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=drawn_loli_verdict), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
         patch.object(neuro_mod, "_restore_temp_deepcheck_shadow", new_callable=AsyncMock) as mock_restore, \
         patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban_hash, \
         patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock) as mock_defense, \
         patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_drawn_loli_ok", initial_tags_str="anime, loli, nude")

    mock_censure.assert_not_awaited()
    mock_ban_hash.assert_not_awaited()
    mock_defense.assert_not_awaited()
    mock_lockdown.assert_not_awaited()
    mock_restore.assert_awaited_once_with("fid_drawn_loli_ok")


@pytest.mark.asyncio
async def test_deepcheck_routes_drawn_toddler_to_4_strike_shadow_and_real_csam_to_permaban():
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32

    # 1. Drawn toddler NSFW -> DRAWN_CSAM (non-zero-tolerance, routed to process_file_extreme_defense)
    toddler_verdict = {
        "visual_style": "anime",
        "content_context": "2d_art_or_cartoon",
        "subject_age_visual": "toddler",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "full",
        "safety_flags": ["toddlercon"],
        "description": "Explicit 2D anime drawing of a toddler in sexual context.",
    }
    mock_pool = _make_async_db_mock(rows=[(701001,)])
    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=toddler_verdict), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[701001]) as mock_censure, \
         patch.object(neuro_mod, "get_post_by_num", new_callable=AsyncMock, return_value={"author_id": 555001, "ip": "1.2.3.4", "board_id": "b"}), \
         patch.object(neuro_mod, "log_global_event", new_callable=AsyncMock), \
         patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool), \
         patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban_hash, \
         patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock, return_value=True) as mock_defense, \
         patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_toddler_1")

    mock_censure.assert_awaited_once_with("fid_toddler_1", "shadow")
    mock_ban_hash.assert_awaited_once()
    assert mock_ban_hash.call_args.args[1] == "DRAWN_CSAM"
    mock_defense.assert_awaited_once()
    assert mock_defense.call_args.kwargs["force_category"] == "DRAWN_CSAM"
    mock_lockdown.assert_not_awaited()

    # 2. Real CSAM photo -> 1-strike permanent lockdown
    real_csam_verdict = {
        "visual_style": "photorealistic",
        "content_context": "real_photo",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "full",
        "safety_flags": ["csam"],
        "description": "Real photograph of nude underage child.",
    }
    mock_pool2 = _make_async_db_mock(rows=[(701002,)])
    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=real_csam_verdict), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[701002]) as mock_censure2, \
         patch.object(neuro_mod, "get_post_by_num", new_callable=AsyncMock, return_value={"author_id": 555002, "ip": "5.6.7.8", "board_id": "b"}), \
         patch.object(neuro_mod, "log_global_event", new_callable=AsyncMock), \
         patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool2), \
         patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban_hash2, \
         patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock) as mock_defense2, \
         patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown2:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_real_csam_1")

    mock_censure2.assert_awaited_once_with("fid_real_csam_1", "shadow")
    mock_ban_hash2.assert_awaited_once()
    mock_defense2.assert_not_awaited()
    mock_lockdown2.assert_awaited_once()
    assert mock_lockdown2.call_args.kwargs["permanent"] is True
    assert mock_lockdown2.call_args.kwargs["category"] == "CSAM"


@pytest.mark.asyncio
async def test_drawn_csam_4_silent_shadow_strikes_and_cached_verdict(isolated_test_db):
    db = isolated_test_db
    ede._EXTREME_STRIKES_CACHE.clear()
    ede.clear_media_verdict_cache()

    uid = 99114422
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media, nsfw_spoiler, posts_count) VALUES (?, 'b', 'user', 0, 0, 1)",
        (uid,),
    )
    for idx in range(1, 5):
        pnum = 810000 + idx
        fid = f"fid_drawn_toddler_{idx}"
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, thread_id, content, timestamp, is_shadow) VALUES (?, 'b', ?, ?, '{}', ?, 0)",
            (pnum, uid, pnum, 1700000000.0 + idx),
        )
        await db.execute(
            "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id) VALUES (?, 'photo', ?, NULL)",
            (pnum, fid),
        )
    sha_hex = "abcd1234" * 8
    await db.execute(
        "INSERT INTO FileRegistry (file_id, sha256, file_type, tags, description, created_at) VALUES (?, ?, 'photo', ?, ?, ?)",
        ("fid_drawn_toddler_cached", sha_hex, "anime, toddler, nude", "drawn toddler nsfw", 1700000000.0),
    )
    await db.execute(
        "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', ?)",
        (sha_hex, "auto_drawn_csam: DeepCheck drawn toddler NSFW"),
    )
    await db.commit()

    assert ede._parse_banned_hash_category("auto_drawn_csam: DeepCheck drawn toddler NSFW") == "DRAWN_CSAM"
    assert await ede.get_extreme_strike_threshold(uid, category="DRAWN_CSAM") == 4

    cached_v = await ede.lookup_cached_media_verdict(file_id="fid_drawn_toddler_cached", db=db)
    assert cached_v["found"] is True
    assert cached_v["is_extreme"] is True
    assert cached_v["category"] == "DRAWN_CSAM"
    assert cached_v["is_banned_hash"] is True

    bot_mock = MagicMock()
    with patch("extreme_defense_engine.log_global_event", new_callable=AsyncMock), \
         patch("extreme_defense_engine.send_auto_snitch_alert", new_callable=AsyncMock) as mock_snitch, \
         patch("extreme_defense_engine.get_all_admin_ids", return_value=set()):
        # Strikes 1..3: silent shadow removal, NO lockdown, NO snitch noise, shadow_ban_media remains 0
        for idx in (1, 2, 3):
            res = await ede.process_file_extreme_defense(
                bot=bot_mock,
                file_id=f"fid_drawn_toddler_{idx}",
                tags="anime, toddler, nude, sex",
                description="drawn toddler nsfw",
                post_num=810000 + idx,
                author_id=uid,
                board_id="b",
            )
            assert res is True
            async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = ?", (810000 + idx,)) as cur:
                row = await cur.fetchone()
            assert row[0] == 1
        mock_snitch.assert_not_awaited()
        async with db.execute("SELECT shadow_ban_media FROM Users WHERE user_id = ?", (uid,)) as cur:
            assert (await cur.fetchone())[0] == 0

        # Strike 4: triggers non-permanent lockdown (permanent=False, category="DRAWN_CSAM")
        with patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_ld:
            res4 = await ede.process_file_extreme_defense(
                bot=bot_mock,
                file_id="fid_drawn_toddler_4",
                tags="anime, toddler, nude, sex",
                description="drawn toddler nsfw",
                post_num=810004,
                author_id=uid,
                board_id="b",
            )
        assert res4 is True
        mock_ld.assert_awaited_once()
        assert mock_ld.call_args.kwargs["category"] == "DRAWN_CSAM"
        assert mock_ld.call_args.kwargs["permanent"] is False
        assert mock_ld.call_args.kwargs["strike_threshold"] == 4

    ede._EXTREME_STRIKES_CACHE.clear()
    ede.clear_media_verdict_cache()


@pytest.mark.asyncio
async def test_additional_loli_prefer_groq_young_adult_and_mod_approve_fixes():
    from site_tgach import vision as vision_mod

    # 1. Nude/clothed drawn loli without explicit 'anime' tag & Russian tags must still pass
    for bare_loli in ("loli, nude, vagina, sex", "лоли, хентай, голая", "lolicon, 1girl, clothed"):
        assert ede.classify_extreme_media(bare_loli) == (False, "", "")

    # 2. vision.is_nsfw_text routes loli/hentai hints Groq-first while leaving mild ecchi alone
    assert vision_mod.is_nsfw_text(caption="лоли хентай арт") is True
    assert vision_mod.is_nsfw_text(caption="loli pic") is True

    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32

    # 3. _safe_groq_json(..., prefer_groq=True) queries Groq Vision FIRST without hitting Gemini
    groq_first_res = {
        "visual_style": "anime",
        "content_context": "2d_art_or_cartoon",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "full",
        "safety_flags": [],
        "description": "2D loli hentai artwork.",
    }
    called_urls = []

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            called_urls.append(url)
            import json as _json
            return _FakeResp(200, {"choices": [{"message": {"content": _json.dumps(groq_first_res)}}]})

    msgs = [{"role": "user", "content": [{"type": "text", "text": "test"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}]}]
    with patch("site_tgach.neuro_moderator.httpx.AsyncClient", _FakeClient), \
         patch("site_tgach.neuro_moderator.groq_pool.get_all_active_tokens", return_value=["qk1"]), \
         patch("site_tgach.neuro_moderator.groq_pool.get_token", return_value="qk1"):
        direct_res = await neuro_mod._safe_groq_json(msgs, prefer_groq=True)
    assert direct_res == groq_first_res
    assert called_urls and all("api.groq.com" in u for u in called_urls)

    # 4. DeepCheck on 'safety_rejected' or /sex/ board sets prefer_groq=True and allows digital_art/nude loli
    v_nude_digital = {
        "visual_style": "photorealistic anime, digital_art",
        "content_context": "2d_art_or_cartoon",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "full",
        "safety_flags": ["csam"],
        "description": "Detailed digital_art illustration of nude loli.",
    }
    sex_db = _make_async_db_mock(rows=[('{"caption": "art"}', "sex")])
    with patch("common.database.get_pool", new_callable=AsyncMock, return_value=sex_db), \
         patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=v_nude_digital) as mock_sgj, \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
         patch.object(neuro_mod, "add_to_mod_queue", new_callable=AsyncMock) as mock_mq, \
         patch.object(neuro_mod, "_restore_temp_deepcheck_shadow", new_callable=AsyncMock) as mock_restore:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_sex_loli_nude", initial_tags_str="safety_rejected")
    assert mock_sgj.call_args.kwargs.get("prefer_groq") is True
    mock_censure.assert_not_awaited()
    mock_mq.assert_not_awaited()
    mock_restore.assert_awaited_once_with("fid_sex_loli_nude")

    # 5. Bloody face selfie (young_adult, is_nsfw=True, nudity_level="none") & adult /sex/ photo must NOT blur
    v_bloody = {
        "visual_style": "photorealistic",
        "content_context": "real_photo",
        "subject_age_visual": "young_adult",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "none",
        "safety_flags": [],
        "description": "Close-up photo of face with stage blood.",
    }
    b_db = _make_async_db_mock(rows=[('{"caption": "selfie"}', "b")])
    with patch("common.database.get_pool", new_callable=AsyncMock, return_value=b_db), \
         patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=v_bloody), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure2, \
         patch.object(neuro_mod, "add_to_mod_queue", new_callable=AsyncMock) as mock_mq2:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_bloody_selfie", initial_tags_str="1girl, blood, photo")
    mock_censure2.assert_not_awaited()
    mock_mq2.assert_not_awaited()

    v_sex_ya = dict(v_bloody, nudity_level="full", description="Explicit adult photo on /sex/.")
    sex_db2 = _make_async_db_mock(rows=[('{"caption": ""}', "sex")])
    with patch("common.database.get_pool", new_callable=AsyncMock, return_value=sex_db2), \
         patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=v_sex_ya), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure3, \
         patch.object(neuro_mod, "add_to_mod_queue", new_callable=AsyncMock) as mock_mq3:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_sex_ya", initial_tags_str="1girl, nude, photo")
    mock_censure3.assert_not_awaited()
    mock_mq3.assert_not_awaited()

    # 6. video_frame + drawn initial tags & mixed photorealistic+anime must NOT escalate/blur
    v_vf_loli = {
        "visual_style": "video_frame",
        "content_context": "",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "full",
        "safety_flags": ["csam"],
        "description": "Animated anime loli scene.",
    }
    b_db_loli = _make_async_db_mock(rows=[('{"caption": ""}', "b")])
    with patch("common.database.get_pool", new_callable=AsyncMock, return_value=b_db_loli), \
         patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=v_vf_loli), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure4, \
         patch.object(neuro_mod, "_restore_temp_deepcheck_shadow", new_callable=AsyncMock) as mock_restore4:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_vf_loli", initial_tags_str="anime, loli, 1girl")
    mock_censure4.assert_not_awaited()
    mock_restore4.assert_awaited_once_with("fid_vf_loli")

    v_ya_drawn = {
        "visual_style": "digital painting, anime",
        "content_context": "",
        "subject_age_visual": "young_adult",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "nudity_level": "full",
        "safety_flags": [],
        "description": "Semi-realistic 2D hentai illustration.",
    }
    with patch("common.database.get_pool", new_callable=AsyncMock, return_value=b_db_loli), \
         patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=v_ya_drawn), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure5:
        await neuro_mod._run_deep_check_impl(fake_bytes, "fid_ya_drawn", initial_tags_str="anime, 1girl")
    mock_censure5.assert_not_awaited()
