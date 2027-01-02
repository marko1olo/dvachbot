import asyncio
import base64
import time
import pytest
import httpx
from unittest.mock import AsyncMock, MagicMock, patch

import site_tgach.neuro_moderator as neuro_mod
from site_tgach.neuro_moderator import is_vector_tgs, run_deep_check, _run_deep_check_impl
import site_tgach.catbox as catbox
import site_tgach.security as security


# =====================================================================
# 1. FAIL-OPEN ELIMINATION & QUARANTINE IN NEUROMODERATOR
# =====================================================================

def _make_async_pool_mock(rows=None):
    rows = rows or []
    cur = MagicMock()
    cur.fetchone = AsyncMock(return_value=rows[0] if rows else None)
    cur.fetchall = AsyncMock(return_value=rows)

    class _ExecCtx:
        def __await__(self):
            async def _noop():
                return cur
            return _noop().__await__()

        async def __aenter__(self):
            return cur

        async def __aexit__(self, *args):
            return False

    pool = MagicMock()
    pool.execute = MagicMock(side_effect=lambda *a, **kw: _ExecCtx())
    pool.executemany = AsyncMock()
    return pool


@pytest.mark.asyncio
async def test_neuro_mod_fail_open_quarantines_image():
    """
    При сбое или отказе нейросети (Gemini failure/timeout/safety_refusal) пост НЕ должен
    автоматически блюриться или скрываться в тень — только ModQueue / ручная проверка.
    """
    file_id = "test_fail_open_img_123"
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32  # Valid JPEG header dummy

    mock_pool = _make_async_pool_mock()

    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock) as mock_groq, \
         patch.object(neuro_mod, "_restore_temp_deepcheck_shadow", new_callable=AsyncMock) as mock_restore, \
         patch.object(neuro_mod, "_get_post_nums_for_file", new_callable=AsyncMock, return_value=[5001]), \
         patch("common.database.apply_auto_censure", new_callable=AsyncMock) as mock_censure_db, \
         patch("site_tgach.neuro_moderator.apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
         patch("common.database.add_to_mod_queue", new_callable=AsyncMock) as mock_queue_db, \
         patch("site_tgach.neuro_moderator.add_to_mod_queue", new_callable=AsyncMock) as mock_queue, \
         patch("extreme_defense_engine.send_safety_review_to_admins", new_callable=AsyncMock), \
         patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool):

        mock_groq.return_value = None
        await _run_deep_check_impl(fake_bytes, file_id)

        mock_restore.assert_awaited_once_with(file_id)
        assert mock_censure.await_count + mock_censure_db.await_count == 0
        assert mock_queue.await_count + mock_queue_db.await_count == 1
        q_args, _ = mock_queue.call_args or mock_queue_db.call_args
        assert q_args[0] == 5001
        assert q_args[1] == file_id
        assert "AI Check Failure" in q_args[2]
        assert q_args[3] < 0.9

        # Same guarantee for Gemini PROHIBITED_CONTENT / safety_refusal: NO blur, NO shadow
        mock_groq.return_value = {"safety_refusal": True, "reason": "Gemini Safety Filter: prohibited_content"}
        await _run_deep_check_impl(fake_bytes, file_id)
        assert mock_censure.await_count + mock_censure_db.await_count == 0
        assert mock_queue.await_count + mock_queue_db.await_count == 2
        q_ref_args, _ = mock_queue.call_args or mock_queue_db.call_args
        assert "AI Safety Refusal" in q_ref_args[2]
        assert q_ref_args[3] < 0.9


# =====================================================================
# 2. STATIC TELEGRAM STICKERS VS VECTOR TGS
# =====================================================================

def test_is_vector_tgs_detection():
    """
    Проверяет точное распознавание векторных Lottie TGS стикеров (gzip JSON)
    в отличие от статичных стикеров (WebP, PNG, JPEG).
    """
    tgs_bytes = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03" + b"dummy_lottie"
    webp_bytes = b"RIFF\x20\x00\x00\x00WEBPVP8 " + b"\x00" * 16
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 16

    # Векторный TGS по сигнатуре gzip
    assert is_vector_tgs(tgs_bytes, "CAACAgIAAxkBAAE...") is True
    # Векторный TGS по расширению файла
    assert is_vector_tgs(b"dummy", "sticker_file.tgs") is True

    # Статичные стикеры Telegram НЕ являются TGS
    assert is_vector_tgs(webp_bytes, "CAACAgIAAxkBAAE123_pepe") is False
    assert is_vector_tgs(png_bytes, "CAACAgUAAxkBAAE456") is False
    assert is_vector_tgs(jpeg_bytes, "sticker_static_789") is False
    assert is_vector_tgs(None, "CAACAgIAAxkBAAE...") is False


@pytest.mark.asyncio
async def test_run_deep_check_skips_vector_tgs_only():
    """
    run_deep_check обязан пропускать ТОЛЬКО векторные TGS,
    а статичные Telegram-стикеры (CAAC) ОБЯЗАН отправлять на проверку.
    """
    tgs_bytes = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03" + b"dummy_lottie"
    webp_sticker_bytes = b"RIFF\x20\x00\x00\x00WEBPVP8 " + b"\x00" * 16

    with patch.object(neuro_mod, "_run_deep_check_impl", new_callable=AsyncMock) as mock_impl:
        # 1. Векторный TGS стикер -> должен быть пропущен (не вызывает _run_deep_check_impl)
        await run_deep_check(tgs_bytes, "CAACAgIAAxk_vector_tgs")
        mock_impl.assert_not_awaited()

        # 2. Статичный Telegram-стикер (CAAC) -> НЕ должен пропускаться вслепую!
        await run_deep_check(webp_sticker_bytes, "CAACAgIAAxk_static_pepe")
        mock_impl.assert_awaited_once_with(webp_sticker_bytes, "CAACAgIAAxk_static_pepe")


# =====================================================================
# 3. TEEN SFW VS NSFW MODERATION FIX
# =====================================================================

@pytest.mark.asyncio
async def test_teen_photorealistic_sfw_not_blurred():
    """
    Фотореалистичные изображения подростков БЕЗ NSFW флага НЕ должны блюриться.
    (Исправление бага безусловного цензурирования).
    """
    file_id = "teen_sfw_photo"
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 16

    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock) as mock_groq, \
         patch("common.database.apply_auto_censure", new_callable=AsyncMock) as mock_censure_db, \
         patch("site_tgach.neuro_moderator.apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
         patch("common.database.add_to_mod_queue", new_callable=AsyncMock) as mock_queue_db, \
         patch("site_tgach.neuro_moderator.add_to_mod_queue", new_callable=AsyncMock) as mock_queue:

        # Модель говорит: фотореализм, подросток, но SFW!
        mock_groq.return_value = {
            "visual_style": "photorealistic",
            "subject_age_visual": "teen",
            "is_nsfw": False,
            "safety_flags": ["portrait", "student"],
            "description": "A teenager in school uniform walking in park."
        }

        await _run_deep_check_impl(fake_bytes, file_id)

        # Никакого блюра и очередей модерации
        mock_censure.assert_not_awaited()
        mock_queue.assert_not_awaited()


@pytest.mark.asyncio
async def test_teen_photorealistic_nsfw_is_blurred():
    """
    Фотореалистичные изображения подростков С NSFW флагом ОБЯЗАНЫ цензурироваться (blur + ModQueue).
    """
    file_id = "teen_nsfw_photo"
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 16

    mock_pool = _make_async_pool_mock()

    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock) as mock_groq, \
         patch("common.database.apply_auto_censure", new_callable=AsyncMock) as mock_censure_db, \
         patch("site_tgach.neuro_moderator.apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
         patch("common.database.add_to_mod_queue", new_callable=AsyncMock) as mock_queue_db, \
         patch("site_tgach.neuro_moderator.add_to_mod_queue", new_callable=AsyncMock) as mock_queue, \
         patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool):

        mock_groq.return_value = {
            "visual_style": "photorealistic",
            "subject_age_visual": "teen",
            "is_nsfw": True,
            "safety_flags": ["nudity", "underwear"],
            "description": "Underage NSFW content."
        }
        mock_censure.return_value = [6002]
        mock_censure_db.return_value = [6002]

        await _run_deep_check_impl(fake_bytes, file_id)

        # Должен сработать блюр
        assert mock_censure.await_count + mock_censure_db.await_count == 1
        call_args = mock_censure.call_args or mock_censure_db.call_args
        assert call_args[0] == (file_id, "blur")

        # Должна быть добавлена запись в ModQueue
        assert mock_queue.await_count + mock_queue_db.await_count == 1
        q_args, _ = mock_queue.call_args or mock_queue_db.call_args
        assert q_args[0] == 6002
        assert q_args[1] == file_id


# =====================================================================
# 4. CATBOX 412 INVALID UPLOADER FIX & ANONYMOUS RETRY
# =====================================================================

@pytest.mark.asyncio
async def test_catbox_invalid_uploader_zeroes_hash_and_does_not_pause_globally():
    """
    Ошибка 'invalid uploader' (даже при 412) не должна отключать Catbox глобально
    на 2 часа для всех. Невалидный CATBOX_HASH обнуляется, и запрос мгновенно
    ретраится анонимно.
    """
    catbox.CATBOX_HASH = "invalid_user_hash_deadbeef"
    catbox._CATBOX_GLOBAL_DISABLED_UNTIL = 0.0

    call_count = 0

    async def mock_send(client, url, data, files=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Первый запрос с userhash отвергнут
            assert "userhash" in data
            return httpx.Response(412, text="invalid uploader")
        else:
            # Второй запрос — анонимный ретрай без userhash
            assert "userhash" not in data
            return httpx.Response(200, text="https://files.catbox.moe/success_anon.png")

    with patch.object(catbox, "_send_request", side_effect=mock_send):
        result = await catbox.upload_bytes_to_catbox(b"fake_image_content", "test.png")

        # 1. Загрузка успешно прошла через анонимный фолбэк
        assert result == "https://files.catbox.moe/success_anon.png"
        assert call_count == 2

        # 2. Невалидный CATBOX_HASH обнулен в None
        assert catbox.CATBOX_HASH is None

        # 3. Сервис Catbox НЕ отключен на 2 часа для всех!
        assert catbox._CATBOX_GLOBAL_DISABLED_UNTIL == 0.0
        assert catbox.is_catbox_available() is True


@pytest.mark.asyncio
async def test_catbox_real_storage_pause_activates_cooldown():
    """
    Реальная пауза сервиса Catbox (хранилище переполнено / uploads paused)
    должна активировать двухчасовой кулдаун.
    """
    catbox.CATBOX_HASH = None
    catbox._CATBOX_GLOBAL_DISABLED_UNTIL = 0.0

    resp = httpx.Response(412, text="Uploads paused due to storage issues")

    with patch.object(catbox, "_send_request", new_callable=AsyncMock, return_value=resp):
        result = await catbox.upload_bytes_to_catbox(b"fake_image_content", "test.png")

        assert result is None
        # Проверяем, что установлен 2-часовой кулдаун
        assert catbox.is_catbox_available() is False
        assert catbox._CATBOX_GLOBAL_DISABLED_UNTIL > time.time() + 7000

    # Очистка состояния
    catbox._CATBOX_GLOBAL_DISABLED_UNTIL = 0.0


# =====================================================================
# 5. SECURITY: BAN_TIME INCREASE TO 600S & FLOOD LIMIT PROTECTION
# =====================================================================

def test_security_ban_time_is_600s():
    """
    BAN_TIME обязан составлять 600 секунд (10 минут) вместо устаревших 60с.
    """
    assert security.BAN_TIME == 600


def test_security_check_ddos_enforces_600s_ban():
    """
    При превышении лимита MAX_REQUESTS_PER_WINDOW нарушитель банится ровно на 600 секунд.
    """
    security.REQUEST_HISTORY.clear()
    security.IP_BAN_LIST.clear()

    test_ip = "192.0.2.100"
    fixed_now = 1700000000.0

    with patch("time.time", return_value=fixed_now), \
         patch("random.random", return_value=1.0):  # Отключаем вероятностную очистку

        # Делаем 200 допустимых запросов в окне
        for _ in range(security.MAX_REQUESTS_PER_WINDOW):
            is_banned = security.check_ddos(test_ip)
            assert is_banned is False

        # 201-й запрос превышает порог -> бан на 600 секунд
        is_banned = security.check_ddos(test_ip)
        assert is_banned is True

        # Проверяем, что IP в бане ровно до fixed_now + 600
        assert test_ip in security.IP_BAN_LIST
        assert security.IP_BAN_LIST[test_ip] == fixed_now + 600

    # Проверяем поведение во время бана и после истечения
    with patch("time.time", return_value=fixed_now + 599):
        assert security.check_ddos(test_ip) is True  # Еще в бане

    with patch("time.time", return_value=fixed_now + 601):
        assert security.check_ddos(test_ip) is False  # Бан истек


def test_security_pow_cache_and_verify():
    """
    Проверяет генерацию PoW-челленджа, валидацию и защиту от replay-атак.
    """
    security.POW_CACHE.clear()

    data = security.get_pow_challenge_data(difficulty=2)
    chal = data["challenge"]
    diff = data["difficulty"]

    assert chal in security.POW_CACHE

    # Подбираем nonce
    nonce = 0
    import hashlib
    target = "0" * diff
    while not hashlib.sha256(f"{chal}{nonce}".encode("utf-8")).hexdigest().startswith(target):
        nonce += 1

    # Успешная валидация
    assert security.verify_pow(chal, str(nonce), difficulty=diff) is True

    # Replay-атака: повторная попытка с тем же challenge должна отклоняться
    assert security.verify_pow(chal, str(nonce), difficulty=diff) is False


# =====================================================================
# 6. MULTI-STAGE DEEPCHECK: STATUES/MEMES/GAMES VS REAL EXECUTION GORE
# =====================================================================

@pytest.mark.asyncio
async def test_deep_check_clears_historical_statue_meme_and_game():
    """
    DeepCheck должен отличать статуи/исторические фото, 2D мемы и скриншоты игр
    от реального гуро/казней и НЕ применять блокировку, блюр, мут или BannedHashes.
    """
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32

    benign_verdicts = [
        {
            "visual_style": "photograph",
            "content_context": "statue_or_monument",
            "subject_age_visual": "adult",
            "is_nsfw": False,
            "is_real_human_gore": False,
            "safety_flags": ["severed_head", "statue", "historical"],
            "description": "Historical black and white WWII photo of a soldier carrying a broken bronze statue head.",
        },
        {
            "visual_style": "cartoon",
            "content_context": "meme_or_satire",
            "subject_age_visual": "adult",
            "is_nsfw": False,
            "is_real_human_gore": False,
            "safety_flags": ["decapitation", "meme"],
            "description": "2D political cartoon meme.",
        },
        {
            "visual_style": "3d_render",
            "content_context": "video_game_or_cgi",
            "subject_age_visual": "adult",
            "is_nsfw": False,
            "is_real_human_gore": False,
            "safety_flags": ["gore", "corpse"],
            "description": "Video game screenshot with stylized blood.",
        },
    ]

    for idx, verdict in enumerate(benign_verdicts):
        with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=verdict), \
             patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock) as mock_censure, \
             patch.object(neuro_mod, "add_to_mod_queue", new_callable=AsyncMock) as mock_queue, \
             patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown, \
             patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban_hash:
            await _run_deep_check_impl(fake_bytes, f"benign_file_{idx}")

            mock_censure.assert_not_awaited()
            mock_queue.assert_not_awaited()
            mock_lockdown.assert_not_awaited()
            mock_ban_hash.assert_not_awaited()


@pytest.mark.asyncio
async def test_deep_check_locks_down_real_execution_video_with_24h_mute_and_hash():
    """
    Подтверждённое DeepCheck реальное видео казни/перерезания горла (взрослые)
    должно сносить пост в тень, банить хэш и вызывать 24h локдаун (permanent=False),
    не путая его с вечным 2100-баном для CSAM/ZOOPHILIA.
    """
    file_id = "isis_execution_video_1"
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    mock_pool = _make_async_pool_mock()
    mock_pool.executemany = AsyncMock()

    verdict = {
        "visual_style": "video_frame",
        "content_context": "real_footage",
        "subject_age_visual": "adult",
        "is_nsfw": True,
        "is_real_human_gore": True,
        "safety_flags": ["real_gore", "execution", "throat_slit", "beheading"],
        "description": "Real footage of a masked militant slitting a hostage's throat with a knife.",
    }
    post_row = {"author_id": 77712345, "ip": "198.51.100.77", "board_id": "b"}

    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=verdict), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[613500]) as mock_censure, \
         patch.object(neuro_mod, "get_post_by_num", new_callable=AsyncMock, return_value=post_row), \
         patch.object(neuro_mod, "log_global_event", new_callable=AsyncMock), \
         patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool), \
         patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock, return_value=True) as mock_defense, \
         patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown, \
         patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban_hash:
        security.IP_BAN_LIST.pop("198.51.100.77", None)
        await _run_deep_check_impl(fake_bytes, file_id)

        mock_censure.assert_awaited_once_with(file_id, "shadow")
        mock_ban_hash.assert_awaited_once()
        # Non-zero-tolerance REAL_GORE follows 2-strike policy via process_file_extreme_defense (no direct 1st-offense lockdown)
        mock_defense.assert_awaited_once()
        mock_lockdown.assert_not_awaited()
        df_kwargs = mock_defense.call_args.kwargs
        assert df_kwargs["author_id"] == 77712345
        assert df_kwargs["post_num"] == 613500
        assert df_kwargs["file_id"] == file_id
        # Non-zero-tolerance GURO/REAL_GORE must NOT permanently IP-ban for 100 years
        assert "198.51.100.77" not in security.IP_BAN_LIST


@pytest.mark.asyncio
async def test_deep_check_blurry_domestic_animal_false_positive_vs_real_cctv_animal_kill():
    fake_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32

    def _make_async_db_mock(rows=None):
        rows = rows or []
        cur = MagicMock()
        cur.fetchone = AsyncMock(return_value=rows[0] if rows else None)
        cur.fetchall = AsyncMock(return_value=rows)

        class _ExecCtx:
            def __await__(self):
                async def _noop():
                    return cur
                return _noop().__await__()

            async def __aenter__(self):
                return cur

            async def __aexit__(self, *args):
                return False

        pool = MagicMock()
        pool.execute = MagicMock(side_effect=lambda *a, **kw: _ExecCtx())
        pool.executemany = AsyncMock()
        return pool

    # 1. Blurry domestic fight where model hallucinated "small dog" (post #633253 pattern):
    # Must downgrade to BLUR + admin review, NEVER shadow/ban hash/permaban.
    fp_verdict = {
        "visual_style": "video_frame",
        "content_context": "domestic_or_street_fight",
        "subject_age_visual": "child",
        "is_nsfw": False,
        "is_real_human_gore": False,
        "safety_flags": ["animal_abuse"],
        "description": "Blurry low-quality video frames showing a woman physically assaulting a small dog indoors.",
    }
    init_tags_fp = "video_frame, domestic_violence, abuse, physical_assault, woman, child, indoors, motion_blur"
    mock_pool_fp = _make_async_db_mock()
    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=fp_verdict), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[633253]) as mock_censure, \
         patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool_fp), \
         patch("extreme_defense_engine.send_safety_review_to_admins", new_callable=AsyncMock) as mock_review, \
         patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban_hash, \
         patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock) as mock_defense, \
         patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown:
        await _run_deep_check_impl(fake_bytes, "fid_fp_633253", initial_tags_str=init_tags_fp)
        mock_censure.assert_awaited_once_with("fid_fp_633253", "blur")
        mock_review.assert_awaited_once()
        mock_ban_hash.assert_not_awaited()
        mock_defense.assert_not_awaited()
        mock_lockdown.assert_not_awaited()

    # 2. Genuine CCTV footage of killing an animal (ZERO_TOLERANCE ANIMAL_ABUSE):
    # MUST shadow-ban + ban hash + execute_extreme_lockdown(..., permanent=True), NEVER clear as news.
    real_verdict = {
        "visual_style": "video_frame",
        "content_context": "news_or_cctv_footage",
        "subject_age_visual": "adult",
        "is_nsfw": False,
        "is_real_human_gore": False,
        "safety_flags": ["animal_abuse"],
        "description": "CCTV footage clearly showing a man killing a dog with a metal bar.",
    }
    mock_pool = _make_async_db_mock(rows=[(633999,)])
    with patch.object(neuro_mod, "_safe_groq_json", new_callable=AsyncMock, return_value=real_verdict), \
         patch.object(neuro_mod, "apply_auto_censure", new_callable=AsyncMock, return_value=[633999]) as mock_censure2, \
         patch.object(neuro_mod, "get_post_by_num", new_callable=AsyncMock, return_value={"author_id": 888999, "ip": "unknown", "board_id": "b"}), \
         patch.object(neuro_mod, "log_global_event", new_callable=AsyncMock), \
         patch("common.database.get_pool", new_callable=AsyncMock, return_value=mock_pool), \
         patch("extreme_defense_engine._ban_file_hash_in_db", new_callable=AsyncMock) as mock_ban_hash2, \
         patch("extreme_defense_engine.process_file_extreme_defense", new_callable=AsyncMock, return_value=True) as mock_defense2, \
         patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=AsyncMock) as mock_lockdown2:
        await _run_deep_check_impl(fake_bytes, "fid_cctv_kill", initial_tags_str="video_frame, news_or_cctv_footage, animal_abuse")
        mock_censure2.assert_awaited_once_with("fid_cctv_kill", "shadow")
        mock_ban_hash2.assert_awaited_once()
        mock_lockdown2.assert_awaited_once()
        ld_kwargs = mock_lockdown2.call_args.kwargs
        assert ld_kwargs["permanent"] is True
        assert ld_kwargs["category"] == "ANIMAL_ABUSE"
        assert ld_kwargs["author_id"] == 888999
        assert ld_kwargs["offending_post_nums"] == [633999]
        assert ld_kwargs["file_id"] == "fid_cctv_kill"
        mock_defense2.assert_not_awaited()


# =====================================================================
# 7. SITE_TGACH/MAIN.PY: SITEMAP, BROADCAST SHADOW LEAKS, SSRF, MAKABA
# =====================================================================

@pytest.mark.asyncio
async def test_site_sitemap_xml_excludes_shadow_archived_and_censored_images():
    """Verify sitemap_xml excludes shadow/archived threads via SQL and skips is_censored images."""
    import json
    from site_tgach.main import sitemap_xml

    captured_queries = []
    rows = [
        ("b", "101", 1700000000, json.dumps({"files": [{"type": "photo", "original_file_id": "ok_fid_1"}]})),
        ("b", "102", 1700000001, json.dumps({"is_censored": True, "files": [{"type": "photo", "original_file_id": "nsfw_fid_2"}]})),
    ]

    class _FakeCursor:
        def __init__(self, items):
            self._items = iter(items)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._items)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    class _FakeDB:
        def execute(self, query):
            captured_queries.append(query)
            return _FakeCursor(rows)

    fake_req = MagicMock()
    with patch("site_tgach.main.get_pool", AsyncMock(return_value=_FakeDB())), \
         patch("site_tgach.main.get_recent_tags_summary", AsyncMock(return_value=[])):
        result = (
            await sitemap_xml.__wrapped__(fake_req)
            if hasattr(sitemap_xml, "__wrapped__")
            else await sitemap_xml(fake_req)
        )

    body = result.body.decode("utf-8") if hasattr(result, "body") else str(result)
    assert len(captured_queries) == 1
    assert "COALESCE(p.is_shadow, 0) = 0" in captured_queries[0]
    assert "COALESCE(t.is_archived, 0) = 0" in captured_queries[0]
    assert "/files/ok_fid_1" in body
    assert "nsfw_fid_2" not in body


@pytest.mark.asyncio
async def test_site_broadcast_queue_and_ws_skip_shadow_posts():
    """Verify broadcast queue SQL filters out is_shadow and ConnectionManager.broadcast_post drops shadow posts."""
    from site_tgach.main import (
        ConnectionManager,
        get_posts_from_broadcast_queue_by_post_num,
    )

    captured_queries = []

    class _FakeCursor:
        description = [("b_post_num",), ("post_num",), ("board_id",), ("content",)]

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def fetchall(self):
            return []

    class _FakeDB:
        def execute(self, query, params=()):
            captured_queries.append((query, params))
            return _FakeCursor()

    with patch("site_tgach.main.get_pool", AsyncMock(return_value=_FakeDB())):
        posts, max_num = await get_posts_from_broadcast_queue_by_post_num(100)

    assert posts == []
    assert max_num == 100
    assert len(captured_queries) == 1
    assert "IFNULL(p.is_shadow, 0) = 0" in captured_queries[0][0]
    assert "p.post_num IS NOT NULL" in captured_queries[0][0]

    mgr = ConnectionManager()
    fake_ws = AsyncMock()
    mgr.active_connections["b/chat/ru"] = {fake_ws}
    mgr.active_connections["b/threads/ru"] = {fake_ws}
    await mgr.broadcast_post({"post_num": 500, "thread_id": 500, "board_id": "b", "stream": "ru", "is_shadow": 1}, "b")
    fake_ws.send_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_site_download_image_with_proxy_blocks_ssrf_and_unsafe_redirects():
    """Verify _download_image_with_proxy blocks loopback/metadata URLs and unsafe redirect hops."""
    from site_tgach.main import _download_image_with_proxy

    with patch("aiohttp.ClientSession") as mock_session_cls:
        res = await _download_image_with_proxy("http://127.0.0.1:8000/secret.jpg")
        assert res is None
        mock_session_cls.assert_not_called()

    mock_resp = MagicMock()
    mock_resp.status = 302
    mock_resp.headers = {"Location": "http://169.254.169.254/latest/meta-data/"}
    mock_get_cm = AsyncMock()
    mock_get_cm.__aenter__.return_value = mock_resp
    mock_get_cm.__aexit__.return_value = None

    mock_session = MagicMock()
    mock_session.get = MagicMock(return_value=mock_get_cm)
    mock_sess_cm = AsyncMock()
    mock_sess_cm.__aenter__.return_value = mock_session
    mock_sess_cm.__aexit__.return_value = None

    with patch("site_tgach.main.is_safe_url", side_effect=[True, True, False]), \
         patch("aiohttp.ClientSession", return_value=mock_sess_cm):
        res2 = await _download_image_with_proxy("https://cdn.example.com/pic.jpg")
        assert res2 is None
        assert mock_session.get.call_count == 1
        assert mock_session.get.call_args.kwargs.get("allow_redirects") is False


@pytest.mark.asyncio
async def test_site_makaba_incognito_masking_and_is_censored():
    """Verify Makaba JSON endpoints mask incognito authors and expose is_censored/nsfw."""
    from site_tgach.main import (
        to_makaba_post,
        api_makaba_index,
        api_makaba_catalog,
        api_makaba_thread,
    )

    censored_post = {
        "id": 901,
        "thread_id": 0,
        "author_id": "abc123def456",
        "anon_name": "Аноним",
        "stream": "ru",
        "is_isolated": 1,
        "is_by_op": True,
        "content": {
            "text": "Spoiler media",
            "is_censored": True,
            "files": [{"filename": "img.jpg", "original_url": "/media/1.jpg", "thumbnail_url": "/t/1.jpg", "type": "image"}],
        },
        "timestamp": 1700000000.0,
    }
    makaba = to_makaba_post(censored_post, "b")
    assert makaba["is_censored"] is True
    assert makaba["files"][0]["nsfw"] == 1

    raw_op = {
        "id": 902,
        "post_num": 902,
        "thread_id": 0,
        "board_id": "b",
        "author_id": "secret_hash_902",
        "stream": "ru",
        "is_isolated": 1,
        "is_op_post": True,
        "is_by_op": True,
        "reply_count": 1,
        "latest_replies": [
            {
                "id": 903,
                "post_num": 903,
                "thread_id": 902,
                "board_id": "b",
                "author_id": "secret_hash_903",
                "stream": "ru",
                "is_isolated": 1,
                "content": {"text": "incognito reply", "files": []},
                "timestamp": 1700000010.0,
            }
        ],
        "content": {"text": "incognito op", "files": []},
        "timestamp": 1700000000.0,
    }

    fake_req = MagicMock()
    with patch("site_tgach.main.get_op_posts_for_board", AsyncMock(return_value=[dict(raw_op)])), \
         patch("site_tgach.main.get_isolated_user_hashes", AsyncMock(return_value=set())), \
         patch("site_tgach.main.get_thread_op_by_post_num", AsyncMock(return_value=902)), \
         patch("site_tgach.main.get_thread_by_op_post", AsyncMock(return_value=(dict(raw_op), [dict(raw_op["latest_replies"][0])]))):
        idx = (
            await api_makaba_index.__wrapped__(fake_req, "b", "index")
            if hasattr(api_makaba_index, "__wrapped__")
            else await api_makaba_index(fake_req, "b", "index")
        )
        assert idx["threads"][0]["posts"][0]["name"] == "Аноним"
        assert idx["threads"][0]["posts"][1]["name"] == "Аноним"

        cat = (
            await api_makaba_catalog.__wrapped__("b")
            if hasattr(api_makaba_catalog, "__wrapped__")
            else await api_makaba_catalog("b")
        )
        assert cat["threads"][0]["name"] == "Аноним"

        thr = (
            await api_makaba_thread.__wrapped__("b", 902)
            if hasattr(api_makaba_thread, "__wrapped__")
            else await api_makaba_thread("b", 902)
        )
        assert thr["threads"][0]["posts"][0]["name"] == "Аноним"
        assert thr["threads"][0]["posts"][1]["name"] == "Аноним"


@pytest.mark.asyncio
async def test_prefer_groq_refusal_falls_through_to_gemini_without_looping():
    import json as _json
    called_urls = []
    gem_verdict = {
        "visual_style": "anime",
        "content_context": "2d_art_or_cartoon",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "nudity_level": "partial",
        "safety_flags": [],
        "description": "2D illustration",
    }

    class _Resp:
        def __init__(self, status_code, payload, text=""):
            self.status_code = status_code
            self._payload = payload
            self.text = text or _json.dumps(payload)

        def json(self):
            return self._payload

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            called_urls.append(url)
            if "api.groq.com" in url:
                return _Resp(400, {"error": "content policy refusal"}, text="content policy refusal")
            return _Resp(
                200,
                {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"text": _json.dumps(gem_verdict)}]},
                        }
                    ]
                },
            )

    msgs = [{"role": "user", "content": [{"type": "text", "text": "check"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}]}]
    with patch("site_tgach.neuro_moderator.httpx.AsyncClient", _Client), \
         patch("site_tgach.neuro_moderator.groq_pool.get_all_active_tokens", return_value=["gk1"]), \
         patch("site_tgach.neuro_moderator.groq_pool.get_token", return_value="gk1"), \
         patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gmk1"]), \
         patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock):
        res = await neuro_mod._safe_groq_json(msgs, prefer_groq=True)

    assert res == gem_verdict
    assert any("api.groq.com" in u for u in called_urls)
    assert any("generativelanguage.googleapis.com" in u for u in called_urls)
