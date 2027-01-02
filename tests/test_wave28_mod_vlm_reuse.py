# -*- coding: utf-8 -*-
"""Wave 28 tests: cached VLM/BannedHashes verdict reuse, rotated file_unique_id lookup,
in-flight coalescing, cross-user post_num isolation, spam regex caching, debuff LLM reuse,
and strict owner boundaries."""

import asyncio
import time
from types import SimpleNamespace
from unittest import mock

import pytest

import common.spam_filter as sf
import extreme_defense_engine as ede
import handlers.message_router as mr


def _close_spawned_coro(coro, *args, **kwargs):
    if asyncio.iscoroutine(coro):
        coro.close()
    return mock.MagicMock()


def test_owner_boundaries_preserved():
    assert "toilet" in ede.COPRO_BODY_CONTEXT
    for forbidden_self_harm in ("убейся", "выйди в окно", "сдохни"):
        assert forbidden_self_harm not in ede.CSAM_EXPLICIT_TAGS
        assert forbidden_self_harm not in ede.EXPLICIT_GURO_TAGS
        assert forbidden_self_harm not in ede.EXPLICIT_COPRO_TAGS
        assert forbidden_self_harm not in sf.RE_CONTEXTUAL_AD_PHRASES.pattern.lower()
        assert forbidden_self_harm not in sf.RE_EXPLICIT_SCAM_BRANDS.pattern.lower()


def test_compiled_token_regex_cache_populates_and_preserves_matches():
    ede._TOKEN_RE_CACHE.clear()
    ede._CTX_TOKEN_RE_CACHE.clear()
    assert ede.classify_extreme_media("photo, abyss-kitten, oral, blowjob") == (False, "", "")
    assert ede.classify_extreme_media("photo, real_life, coprophilia, feces, scat, human")[:2] == (True, "COPRO")
    assert "abyss-kitten" not in ede._TOKEN_RE_CACHE
    assert "coprophilia" in ede._TOKEN_RE_CACHE
    assert len(ede._CTX_TOKEN_RE_CACHE) > 0


@pytest.mark.asyncio
async def test_lookup_cached_media_verdict_file_id_dup_preference_and_ttl_cache(isolated_test_db):
    db = isolated_test_db
    ede.clear_media_verdict_cache()
    fid = "fid_dup_w28_1"
    fuid = "fuid_dup_w28_1"
    now = time.time()

    # Duplicate file_id rows: untagged row inserted first, tagged extreme row second
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'photo', ?, '', '')",
        ("1" * 64, fid, now - 10),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'photo', ?, 'photo, real_life, coprophilia, feces, scat, human', 'copro')",
        ("2" * 64, fid, now),
    )
    await db.commit()

    v1 = await ede.lookup_cached_media_verdict(file_id=fid, file_unique_id=fuid, db=db)
    assert v1["found"] is True
    assert v1["is_extreme"] is True
    assert v1["category"] == "COPRO"
    assert v1["source"] == "file_registry_id"

    # Second lookup hits RAM cache without DB query
    v2 = await ede.lookup_cached_media_verdict(file_id=fid, file_unique_id=fuid, db=object())
    assert v2["source"] == "cache"
    assert v2["is_extreme"] is True
    assert v2["category"] == "COPRO"

    ede.clear_media_verdict_cache(file_id=fid, file_unique_id=fuid)


@pytest.mark.asyncio
async def test_lookup_cached_media_verdict_thumbnail_and_rotated_file_unique_id(isolated_test_db):
    db = isolated_test_db
    ede.clear_media_verdict_cache()
    orig_fid = "fid_orig_w28_rot"
    rotated_fid = "fid_rotated_w28_rot"
    thumb_fid = "fid_thumb_w28_rot"
    fuid = "fuid_shared_w28_rot"
    sha_val = "3" * 64
    now = time.time()

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (98101, 'b', 501, ?, '{}')",
        (now - 60,),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id) VALUES (98101, 'video', ?, ?)",
        (orig_fid, thumb_fid),
    )
    await db.execute(
        "INSERT INTO MediaReposts (board_id, file_unique_id, times, first_post_num, first_seen) VALUES ('b', ?, 2, 98101, ?)",
        (fuid, now - 60),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, created_at, tags, description) "
        "VALUES (?, ?, ?, 'video', ?, 'video, real_life, bestiality, dog, woman', 'real zoo')",
        (sha_val, orig_fid, thumb_fid, now - 55),
    )
    await db.commit()

    # Lookup by thumbnail_id
    vt = await ede.lookup_cached_media_verdict(file_id=thumb_fid, db=db)
    assert vt["found"] is True
    assert vt["source"] == "file_registry_thumb"
    assert vt["is_extreme"] is True
    assert vt["category"] == "ZOOPHILIA"

    # Lookup by completely different rotated file_id using shared file_unique_id
    vr = await ede.lookup_cached_media_verdict(file_id=rotated_fid, file_unique_id=fuid, board_id="b", db=db)
    assert vr["found"] is True
    assert vr["source"] == "media_repost_fuid"
    assert vr["matched_file_id"] == orig_fid
    assert vr["is_extreme"] is True
    assert vr["category"] == "ZOOPHILIA"

    # Subsequent call by rotated_fid alone hits cache populated under fid:<rotated_fid>
    vr2 = await ede.lookup_cached_media_verdict(file_id=rotated_fid, db=object())
    assert vr2["source"] == "cache"
    assert vr2["category"] == "ZOOPHILIA"

    ede.clear_media_verdict_cache()


@pytest.mark.asyncio
async def test_lookup_cached_media_verdict_banned_hash_terminal_and_safety_pending(isolated_test_db):
    db = isolated_test_db
    ede.clear_media_verdict_cache()
    now = time.time()
    sha_bh = "4" * 64
    fid_bh = "fid_bh_w28"
    fid_term = "fid_term_w28"
    fid_safety = "fid_safety_w28"

    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'video', ?, 'video, blurry, indoor', 'ambiguous')",
        (f"{sha_bh}_dup", fid_bh, now),
    )
    await db.execute(
        "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'auto_real_gore: DeepCheck confirmed real human gore/execution')",
        (sha_bh,),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'photo', ?, 'download_failed', '')",
        ("5" * 64, fid_term, now),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'photo', ?, 'safety_rejected', '')",
        ("6" * 64, fid_safety, now),
    )
    await db.commit()

    v_bh = await ede.lookup_cached_media_verdict(file_id=fid_bh, db=db)
    assert v_bh["is_extreme"] is True
    assert v_bh["is_banned_hash"] is True
    assert v_bh["category"] == "REAL_GORE"
    assert v_bh["source"] == "banned_hash"

    v_term = await ede.lookup_cached_media_verdict(file_id=fid_term, db=db)
    assert v_term["found"] is True
    assert v_term["is_terminal"] is True
    assert v_term["is_extreme"] is False

    v_safe = await ede.lookup_cached_media_verdict(file_id=fid_safety, db=db)
    assert v_safe["found"] is True
    assert v_safe["safety_pending"] is True
    assert v_safe["is_extreme"] is False

    # _ban_file_hash_in_db must invalidate stale cached clean verdict for that file_id
    fid_inv = "fid_invalidate_w28"
    sha_inv = "7" * 64
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'photo', ?, 'photo, cat, cute', '')",
        (sha_inv, fid_inv, now),
    )
    await db.commit()
    v_clean = await ede.lookup_cached_media_verdict(file_id=fid_inv, db=db)
    assert v_clean["is_extreme"] is False
    assert f"fid:{fid_inv}" in ede._MEDIA_VERDICT_CACHE

    await ede._ban_file_hash_in_db(fid_inv, "REAL_GORE", "confirmed")
    assert f"fid:{fid_inv}" not in ede._MEDIA_VERDICT_CACHE
    v_after = await ede.lookup_cached_media_verdict(file_id=fid_inv, db=db)
    assert v_after["is_extreme"] is True
    assert v_after["is_banned_hash"] is True

    ede.clear_media_verdict_cache()


@pytest.mark.asyncio
async def test_lookup_cached_media_verdict_inflight_coalescing():
    ede.clear_media_verdict_cache()
    calls = 0

    async def slow_db_lookup(db, fid, fuid, bid):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {
            "found": True,
            "is_extreme": False,
            "is_banned_hash": False,
            "category": "",
            "reason": "",
            "tags": "anime, safe",
            "description": "ok",
            "sha256": "8" * 64,
            "source": "file_registry_id",
            "safety_pending": False,
            "is_terminal": False,
            "matched_file_id": fid or "",
        }

    with mock.patch("extreme_defense_engine.get_pool", new=mock.AsyncMock(return_value=object())), \
         mock.patch("extreme_defense_engine._lookup_cached_media_verdict_db", side_effect=slow_db_lookup):
        results = await asyncio.gather(
            *(ede.lookup_cached_media_verdict(file_id="fid_coal", file_unique_id="fuid_coal") for _ in range(5))
        )

    assert calls == 1
    assert all(r["found"] is True and r["tags"] == "anime, safe" for r in results)
    assert sum(1 for r in results if r["source"] == "cache") == 4
    ede.clear_media_verdict_cache()


@pytest.mark.asyncio
async def test_process_file_extreme_defense_does_not_steal_other_users_post_num(isolated_test_db):
    db = isolated_test_db
    orig_author = 88001111
    new_author = 88002222
    shared_fid = "fid_shared_no_steal"
    orig_post = 98201
    now = time.time()

    await db.execute("INSERT INTO Users (user_id, board_id, role, posts_count) VALUES (?, 'b', 'user', 5)", (orig_author,))
    await db.execute("INSERT INTO Users (user_id, board_id, role, posts_count) VALUES (?, 'b', 'user', 5)", (new_author,))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', ?, ?, '{}', 0)",
        (orig_post, orig_author, now - 60),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'photo', ?)",
        (orig_post, shared_fid),
    )
    await db.commit()

    ede._EXTREME_STRIKES_CACHE.pop(new_author, None)
    try:
        with mock.patch("extreme_defense_engine.log_global_event", new=mock.AsyncMock()), \
             mock.patch("extreme_defense_engine.send_auto_snitch_alert", new=mock.AsyncMock()) as mock_snitch:
            ok = await ede.process_file_extreme_defense(
                bot=mock.AsyncMock(),
                file_id=shared_fid,
                tags="photo, ambiguous",
                description="banned by hash",
                post_num=0,
                author_id=new_author,
                board_id="b",
                force_category="REAL_GORE",
                force_reason="auto_real_gore: DeepCheck verified",
            )
        assert ok is True
        strikes = ede._EXTREME_STRIKES_CACHE.get(new_author, [])
        assert len(strikes) == 1
        assert strikes[0]["post_num"] == 0
        assert mock_snitch.call_args.kwargs["post_num"] == 0

        # Also test post_num=None with known author_id -> must NOT steal orig_author's post_num
        ede._EXTREME_STRIKES_CACHE.pop(new_author, None)
        with mock.patch("extreme_defense_engine.log_global_event", new=mock.AsyncMock()), \
             mock.patch("extreme_defense_engine.send_auto_snitch_alert", new=mock.AsyncMock()) as mock_snitch2:
            ok2 = await ede.process_file_extreme_defense(
                bot=mock.AsyncMock(),
                file_id=shared_fid,
                tags="photo, real_life, coprophilia, feces, scat, human",
                description="repost copro",
                post_num=None,
                author_id=new_author,
                board_id="b",
            )
        assert ok2 is True
        assert mock_snitch2.call_args.kwargs["post_num"] == 0
    finally:
        ede._EXTREME_STRIKES_CACHE.pop(new_author, None)


@pytest.mark.asyncio
async def test_spam_filter_regex_cache_and_veteran_age_skip():
    sf.set_spam_filter_words("b", {"re:badword\\d+"})
    sf._STOP_WORD_REGEX_CACHE.clear()
    with mock.patch("handlers.message_router.is_admin", return_value=False), \
         mock.patch("bot_helpers.is_admin", return_value=False):
        assert sf.is_spam_filtered("hello badword123", "b", 12345, include_links=False) is True
        assert "badword\\d+" in sf._STOP_WORD_REGEX_CACHE
        compiled_obj = sf._STOP_WORD_REGEX_CACHE["badword\\d+"]
        assert sf.is_spam_filtered("clean text", "b", 12345, include_links=False) is False
        assert sf._STOP_WORD_REGEX_CACHE["badword\\d+"] is compiled_obj
    sf.set_spam_filter_words("b", set())
    assert sf._STOP_WORD_REGEX_CACHE == {}

    # Veteran (>=50 posts) and pure forwarded blockquote must skip account-age DB query
    sf.clear_in_memory_shadow_mutes(77111)
    sf._user_request_timestamps.pop(77111, None)
    with mock.patch("common.database.is_shadow_muted", new=mock.AsyncMock(return_value=False)), \
         mock.patch("common.spam_filter.get_user_account_age_days_async", new=mock.AsyncMock(return_value=1.0)) as mock_age:
        muted, _, _ = await sf.evaluate_message_for_autoshadowmute(
            user_id=77111,
            board_id="b",
            content="глянь канал t.me/some_news_channel",
            msg_type="text",
            raw_content_type="text",
            posts_count=120,
            is_forward=False,
            now_ts=time.time(),
        )
        assert muted is False
        mock_age.assert_not_called()

        muted_fwd, _, _ = await sf.evaluate_message_for_autoshadowmute(
            user_id=77111,
            board_id="b",
            content='<blockquote expandable>Новость <a href="https://t.me/+InviteHash">Подписаться</a></blockquote>',
            msg_type="text",
            raw_content_type="text",
            posts_count=5,
            is_forward=True,
            now_ts=time.time(),
        )
        assert muted_fwd is False
        mock_age.assert_not_called()


@pytest.mark.asyncio
async def test_check_spam_uses_rotated_fuid_and_banned_hash_precheck(isolated_test_db):
    db = isolated_test_db
    ede.clear_media_verdict_cache()
    orig_uid = 990011
    reposter_uid = 990022
    orig_fid = "fid_orig_cs_w28"
    rot_fid = "fid_rot_cs_w28"
    fuid = "fuid_cs_w28"
    sha_val = "9" * 64
    now = time.time()

    await db.execute("INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (98301, 'b', ?, ?, '{}')", (orig_uid, now - 30))
    await db.execute("INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (98301, 'video', ?)", (orig_fid,))
    await db.execute("INSERT INTO MediaReposts (board_id, file_unique_id, times, first_post_num, first_seen) VALUES ('b', ?, 2, 98301, ?)", (fuid, now - 30))
    await db.execute("INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'video', ?, 'video, blurry', 'ambiguous')", (sha_val, orig_fid, now - 25))
    await db.execute("INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'auto_real_gore: DeepCheck confirmed')", (sha_val,))
    await db.commit()

    sf.clear_in_memory_shadow_mutes(reposter_uid)
    msg = mock.MagicMock()
    msg.from_user = SimpleNamespace(id=reposter_uid)
    msg.content_type = "video"
    msg.video = SimpleNamespace(file_id=rot_fid, file_unique_id=fuid)
    msg.caption = None
    msg.date = SimpleNamespace(timestamp=lambda: now)
    msg.reply_to_message = None
    msg.media_group_id = None
    msg.bot = mock.AsyncMock()

    captured_calls = []

    def _capture_spawn(coro, *args, **kwargs):
        if asyncio.iscoroutine(coro):
            captured_calls.append((coro.cr_code.co_name, coro.cr_frame.f_locals.copy()))
            coro.close()
        return mock.MagicMock()

    with mock.patch("handlers.message_router.is_admin", return_value=False), \
         mock.patch("handlers.message_router.spawn_task", side_effect=_capture_spawn):
        blocked = await mr.check_spam(reposter_uid, msg, "b")

    assert blocked is True
    assert len(captured_calls) == 1
    fn_name, f_locals = captured_calls[0]
    assert fn_name == "process_file_extreme_defense"
    assert f_locals["post_num"] == 0
    assert f_locals["author_id"] == reposter_uid
    assert f_locals["file_id"] == orig_fid
    assert f_locals["force_category"] == "REAL_GORE"
    ede.clear_media_verdict_cache()


@pytest.mark.asyncio
async def test_handle_media_group_init_blocks_cached_extreme_media_and_poisons_group_id(isolated_test_db):
    db = isolated_test_db
    ede.clear_media_verdict_cache()
    uid = 990033
    fid = "fid_mg_ext_w28"
    fuid = "fuid_mg_ext_w28"
    mg_id = "mg_poison_w28"
    chat_id = 555001
    now = time.time()

    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at, tags, description) VALUES (?, ?, 'photo', ?, 'photo, real_life, coprophilia, feces, scat, human', 'copro')",
        ("a" * 64, fid, now),
    )
    await db.commit()

    mr.board_data.setdefault("b", {"users": {"active": {uid}, "banned": set()}, "mutes": {}, "shadow_mutes": {}})
    sf.clear_in_memory_shadow_mutes(uid)
    mg_key = mr._media_group_state_key(chat_id, mg_id)
    mr.current_media_groups.pop(mg_key, None)

    msg = mock.MagicMock()
    msg.from_user = SimpleNamespace(id=uid)
    msg.chat = SimpleNamespace(id=chat_id)
    msg.message_id = 101
    msg.media_group_id = mg_id
    msg.content_type = "photo"
    msg.photo = [SimpleNamespace(file_id=fid, file_unique_id=fuid)]
    msg.caption = None
    msg.reply_to_message = None
    msg.date = SimpleNamespace(timestamp=lambda: now)
    msg.bot = mock.AsyncMock()
    msg.delete = mock.AsyncMock()
    msg.forward_origin = None
    msg.forward_from = None
    msg.forward_from_chat = None
    msg.forward_sender_name = None
    msg.forward_date = None

    spawned = []

    def _capture(coro, *args, **kwargs):
        if asyncio.iscoroutine(coro):
            spawned.append(coro.cr_code.co_name)
            coro.close()
        return mock.MagicMock()

    try:
        with mock.patch("handlers.message_router.is_admin", return_value=False), \
             mock.patch("common.database.get_shadow_mute_info", new=mock.AsyncMock(return_value={"is_muted": False})), \
             mock.patch("common.spam_filter.get_user_total_posts", new=mock.AsyncMock(return_value=10)), \
             mock.patch("handlers.message_router.spawn_task", side_effect=_capture):
            await mr.handle_media_group_init(msg, board_id="b", stream="ru")

        assert mg_key not in mr.current_media_groups
        assert mg_key in mr.sent_media_groups
        assert "process_file_extreme_defense" in spawned
        assert "complete_media_group_after_delay" not in spawned
    finally:
        mr.current_media_groups.pop(mg_key, None)
        ede.clear_media_verdict_cache()


def test_debuff_llm_meaningful_filter_and_cache():
    mr._DEBUFF_LLM_CACHE.clear()
    assert mr._is_meaningful_debuff_text("https://example.com/some/path") is False
    assert mr._is_meaningful_debuff_text(">>123456") is False
    assert mr._is_meaningful_debuff_text("@someuser") is False
    assert mr._is_meaningful_debuff_text("??? !!!") is False
    assert mr._is_meaningful_debuff_text("Привет мир") is True

    now = time.time()
    mr._set_debuff_llm_cache("cursed", "Привет   мир", "БУРЛК привет", now)
    assert mr._get_debuff_llm_cache("cursed", "привет мир", now + 10.0) == "БУРЛК привет"
    assert mr._get_debuff_llm_cache("schizo", "привет мир", now + 10.0) is None
    assert mr._get_debuff_llm_cache("cursed", "привет мир", now + 700.0) is None
    mr._DEBUFF_LLM_CACHE.clear()
