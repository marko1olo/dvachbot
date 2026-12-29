import pytest
import asyncio
import time
import json
from unittest import mock
from aiogram import types

from extreme_defense_engine import (
    classify_extreme_media,
    register_extreme_strike,
    execute_extreme_lockdown,
    process_file_extreme_defense,
    _EXTREME_STRIKES_CACHE
)

def test_classify_copro():
    # Definite copro
    assert classify_extreme_media("1boy, solo, nudity, penis, feces, scat, mud, masturbation")[0] is True
    assert classify_extreme_media("photo, coprophilia, disgusting, shock")[0] is True
    assert classify_extreme_media("feces, human, defecation, anal")[0] is True

    # Safe / False positive resistance
    assert classify_extreme_media("jazz, scat, singing, vocal, performance")[0] is False
    assert classify_extreme_media("wildlife, nature, animal, dirt, feces, outdoors")[0] is False
    assert classify_extreme_media("toilet, coffee, mug, humor, joke, meme")[0] is False

def test_classify_guro():
    # Definite guro / extreme gore
    assert classify_extreme_media("anime, guro, blood, dark, horror")[0] is True
    assert classify_extreme_media("snuff, crime, torture")[0] is True
    assert classify_extreme_media("dismemberment, severed_head, crime")[0] is True
    assert classify_extreme_media("photo, real_life, gore, wound, corpse, hospital")[0] is True
    assert classify_extreme_media("photo, real_life, decapitation, crime, street")[0] is True
    assert classify_extreme_media("photograph, corpse, dead_body, mutilation")[0] is True

    # Safe / Anime action / Ecchi
    assert classify_extreme_media("anime, 1boy, action, battle, sword, blood, injury")[0] is False
    assert classify_extreme_media("1girl, solo, anime, bikini, breasts, smile")[0] is False
    assert classify_extreme_media("1girl, 1boy, hentai, nude, sex, missionary, cum")[0] is False
    assert classify_extreme_media("cosplay, halloween, costume, jason_voorhees, fake_blood, mask")[0] is False

    # Safe / Political caricatures, cartoons, satire and memes (Zero False Positives)
    # The exact incident from post #587366:
    assert classify_extreme_media("political, meme, anthropomorphic, flag, russia, gore, decapitation, text, digital_art, parody")[0] is False
    assert classify_extreme_media("caricature, satire, drawing, decapitation, politics, humor")[0] is False
    assert classify_extreme_media("wojak, meme, severed_head, funny, cartoon")[0] is False
    assert classify_extreme_media("comic, illustration, sketch, dismemberment, fantasy_battle")[0] is False
    assert classify_extreme_media("editorial_cartoon, political_satire, guillotine, decapitation")[0] is False

@pytest.mark.asyncio
async def test_strike_accumulation_and_lockdown(isolated_test_db):
    db = isolated_test_db
    author_id = 99887766
    board_id = 'b'

    # Insert user into isolated DB
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id)
    )
    # Insert two posts by this user
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7001, 'b', ?, ?, '{\"type\": \"photo\"}')",
        (author_id, time.time() - 100)
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (7001, 'photo', 'file_bad_1')"
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7002, 'b', ?, ?, '{\"type\": \"photo\"}')",
        (author_id, time.time() - 50)
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (7002, 'photo', 'file_bad_2')"
    )
    await db.commit()

    # Clear memory cache for author
    _EXTREME_STRIKES_CACHE.pop(author_id, None)

    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()

    # Strike 1: First bad media
    res1 = await process_file_extreme_defense(
        bot=bot_mock,
        file_id='file_bad_1',
        tags='1boy, adult, nudity, feces, scat, mud, masturbation',
        description='copro',
        post_num=7001,
        author_id=author_id,
        board_id=board_id
    )
    assert res1 is True

    # User should NOT be locked down yet on Strike 1
    async with db.execute("SELECT shadow_ban_media FROM Users WHERE user_id = ?", (author_id,)) as cur:
        row = await cur.fetchone()
        assert row[0] == 0  # not yet banned

    # Strike 2: Second bad media
    res2 = await process_file_extreme_defense(
        bot=bot_mock,
        file_id='file_bad_2',
        tags='anime, guro, dismemberment, horror',
        description='guro',
        post_num=7002,
        author_id=author_id,
        board_id=board_id
    )
    assert res2 is True

    # On Strike >= 2, lockdown MUST be triggered:
    # 1. shadow_ban_media == 1
    async with db.execute("SELECT shadow_ban_media FROM Users WHERE user_id = ?", (author_id,)) as cur:
        row = await cur.fetchone()
        assert row[0] == 1  # Media toggle banned!

    # 2. Shadowmute recorded in Mutes
    async with db.execute("SELECT COUNT(*) FROM Mutes WHERE user_id = ? AND mute_type = 'shadow'", (author_id,)) as cur:
        mutes_count = (await cur.fetchone())[0]
        assert mutes_count >= 1

@pytest.mark.asyncio
async def test_delete_user_posts_foreign_key_safety(isolated_test_db):
    """
    Верифицирует, что delete_user_posts удаляет посты с PostFiles, PostCopies,
    ChannelCopies и т.д. БЕЗ ошибки FOREIGN KEY constraint failed.
    """
    import main
    from main import delete_user_posts

    db = isolated_test_db
    author_id = 11223344
    board_id = 'b'

    # Создаем посты и привязанные дочерние записи
    for p_num in [8001, 8002]:
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', ?, ?, '{}')",
            (p_num, author_id, time.time() - 60)
        )
        await db.execute(
            "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'photo', ?)",
            (p_num, f"fid_{p_num}")
        )
        await db.execute(
            "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (?, 999, ?)",
            (p_num, p_num + 1000)
        )
        await db.execute(
            "INSERT INTO ChannelCopies (post_num, channel_id, message_id) VALUES (?, -100123, ?)",
            (p_num, p_num + 2000)
        )
        await db.execute(
            "INSERT INTO BroadcastQueue (post_num, created_at) VALUES (?, ?)",
            (p_num, time.time())
        )
    await db.commit()

    bot_mock = mock.AsyncMock()

    # Удаляем посты за 60 минут с замоканным get_pool
    with mock.patch.object(main, "get_pool", mock.AsyncMock(return_value=db)):
        deleted_count = await delete_user_posts(bot_mock, author_id, 60, board_id)
        assert deleted_count == 2

    # Проверяем, что в базе всё вычищено
    async with db.execute("SELECT COUNT(*) FROM Posts WHERE author_id = ?", (author_id,)) as cur:
        assert (await cur.fetchone())[0] == 0

    async with db.execute("SELECT COUNT(*) FROM PostFiles WHERE post_num IN (8001, 8002)") as cur:
        assert (await cur.fetchone())[0] == 0

@pytest.mark.asyncio
async def test_cmd_wipe_routing(isolated_test_db):
    """
    Проверяет, что /wipe работает для админа даже если board_id=None (в ЛС бота)
    и корректно разрешает board_id и автора из номера поста.
    """
    import main
    from main import cmd_wipe
    from common.config import ADMIN_IDS

    db = isolated_test_db
    admin_id = next(iter(ADMIN_IDS))

    # Создаем пост в isolated_test_db
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (9001, 'b', 55555, ?, '{}')",
        (time.time(),)
    )
    await db.commit()

    msg = mock.AsyncMock(spec=types.Message)
    msg.from_user = mock.MagicMock(id=admin_id)
    msg.reply_to_message = None
    msg.text = "/wipe 9001 30m"
    msg.caption = None
    msg.answer = mock.AsyncMock()
    msg.delete = mock.AsyncMock()

    with mock.patch.object(main, "get_pool", mock.AsyncMock(return_value=db)):
        # Вызываем с board_id=None (как в ЛС)
        await cmd_wipe(msg, board_id=None, stream='ru')

    assert msg.answer.called
    reply_args = msg.answer.call_args[0][0]
    # Должен сформировать подтверждение вайпа на /b/ с кнопками
    assert "Вайп:" in reply_args or "Wipe" in reply_args
    assert "/b/" in reply_args

@pytest.mark.asyncio
async def test_cmd_sdel_routing(isolated_test_db):
    """
    Проверяет, что /sdel работает по номеру поста без обязательного reply
    и для админа при board_id=None.
    """
    import main
    from main import cmd_sdel
    from common.config import ADMIN_IDS

    db = isolated_test_db
    admin_id = next(iter(ADMIN_IDS))

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (9002, 'b', 66666, ?, '{}', 0)",
        (time.time(),)
    )
    await db.execute(
        "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (9002, 77777, 100)",
    )
    await db.commit()

    msg = mock.AsyncMock(spec=types.Message)
    msg.from_user = mock.MagicMock(id=admin_id)
    msg.reply_to_message = None
    msg.text = "/sdel 9002"
    msg.caption = None
    msg.answer = mock.AsyncMock()
    msg.delete = mock.AsyncMock()
    msg.bot = mock.AsyncMock()
    msg.bot.delete_message = mock.AsyncMock(return_value=True)

    with mock.patch.object(main, "get_pool", mock.AsyncMock(return_value=db)):
        await cmd_sdel(msg, board_id=None, stream='ru')

    assert msg.answer.called
    # В БД пост должен стать is_shadow=1
    async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = 9002") as cur:
        row = await cur.fetchone()
        assert row[0] == 1

@pytest.mark.asyncio
async def test_admin_commands_pm_safety(isolated_test_db):
    """
    Проверяет, что команды админа (/whois, /gunban, /lockdown) не падают
    и не блокируются, когда админ вызывает их в ЛС (board_id=None).
    """
    import main
    from main import cmd_whois, cmd_gunban, cmd_bot_lockdown
    from common.config import ADMIN_IDS

    db = isolated_test_db
    admin_id = next(iter(ADMIN_IDS))

    # /whois in PM
    msg_whois = mock.AsyncMock(spec=types.Message)
    msg_whois.from_user = mock.MagicMock(id=admin_id)
    msg_whois.reply_to_message = None
    msg_whois.text = "/whois 12345"
    msg_whois.caption = None
    msg_whois.answer = mock.AsyncMock()
    msg_whois.delete = mock.AsyncMock()

    with mock.patch.object(main, "get_pool", mock.AsyncMock(return_value=db)):
        await cmd_whois(msg_whois, board_id=None, stream='ru')
    assert msg_whois.answer.called

    # /gunban in PM
    msg_gunban = mock.AsyncMock(spec=types.Message)
    msg_gunban.from_user = mock.MagicMock(id=admin_id)
    msg_gunban.reply_to_message = None
    msg_gunban.text = "/gunban 12345"
    msg_gunban.caption = None
    status_mock = mock.AsyncMock()
    msg_gunban.answer = mock.AsyncMock(return_value=status_mock)
    msg_gunban.delete = mock.AsyncMock()

    with mock.patch.object(main, "get_pool", mock.AsyncMock(return_value=db)):
        await cmd_gunban(msg_gunban, board_id=None, stream='ru')
    assert msg_gunban.answer.called

    # /lockdown in PM
    msg_lock = mock.AsyncMock(spec=types.Message)
    msg_lock.from_user = mock.MagicMock(id=admin_id)
    msg_lock.text = "/lockdown on"
    msg_lock.caption = None
    msg_lock.answer = mock.AsyncMock()

    with mock.patch.object(main, "get_pool", mock.AsyncMock(return_value=db)):
        await cmd_bot_lockdown(msg_lock, board_id=None)
    assert msg_lock.answer.called
    assert "активирован" in msg_lock.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_auto_lockdown_15min_wipe_window_preserves_old_posts(isolated_test_db):
    """
    Верифицирует, что при автоматическом локдауне:
    1. delete_user_posts вызывается с окном 15 минут (а не 1440).
    2. Посты нарушителя старше 15 минут (например, 30 минут назад) НЕ удаляются.
    3. Свежие посты нарушителя (<15 минут назад) и зафиксированные offending_post_nums удаляются.
    4. Текст алерта админам содержит указание на 15-минутное окно зачистки.
    """
    db = isolated_test_db
    author_id = 44556677
    board_id = 'b'
    now = time.time()

    # Вставляем пользователя
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id)
    )

    # Пост 1: Старый нормальный пост (30 минут назад = now - 1800) -> ДОЛЖЕН ОСТАТЬСЯ
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7101, 'b', ?, ?, '{}')",
        (author_id, now - 1800)
    )
    # Пост 2: Свежий нормальный пост (10 минут назад = now - 600) -> ДОЛЖЕН БЫТЬ УДАЛЕН АВТО-ВАЙПОМ 15М
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7102, 'b', ?, ?, '{}')",
        (author_id, now - 600)
    )
    # Пост 3: Свежий шок-пост (2 минуты назад = now - 120) -> ШОК-ПОСТ (offending) -> ДОЛЖЕН БЫТЬ УДАЛЕН
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7103, 'b', ?, ?, '{}')",
        (author_id, now - 120)
    )
    # Пост 4: Свежий шок-пост (30 секунд назад = now - 30) -> ШОК-ПОСТ (offending) -> ДОЛЖЕН БЫТЬ УДАЛЕН
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7104, 'b', ?, ?, '{}')",
        (author_id, now - 30)
    )
    await db.commit()

    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()

    deleted_calls = []
    async def fake_delete_user_posts(bot, user_id, time_period_minutes, b_id):
        deleted_calls.append({
            "user_id": user_id,
            "minutes": time_period_minutes,
            "board_id": b_id
        })
        threshold = time.time() - (time_period_minutes * 60)
        async with db.execute("SELECT post_num FROM Posts WHERE author_id = ? AND timestamp >= ?", (user_id, threshold)) as cur:
            rows = await cur.fetchall()
        p_nums = [r[0] for r in rows]
        if p_nums:
            placeholders = ",".join("?" for _ in p_nums)
            await db.execute(f"DELETE FROM Posts WHERE post_num IN ({placeholders})", p_nums)
            await db.commit()
        return len(p_nums)

    async def fake_delete_single_post(p_num, bot):
        await db.execute("DELETE FROM Posts WHERE post_num = ?", (p_num,))
        await db.commit()
        return 1

    import main
    with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
         mock.patch.object(main, "delete_user_posts", side_effect=fake_delete_user_posts), \
         mock.patch.object(main, "delete_single_post", side_effect=fake_delete_single_post), \
         mock.patch("post_helpers.delete_user_posts", side_effect=fake_delete_user_posts), \
         mock.patch("post_helpers.delete_single_post", side_effect=fake_delete_single_post):

        await execute_extreme_lockdown(
            bot=bot_mock,
            author_id=author_id,
            board_id=board_id,
            category="COPRO",
            reason="Explicit copro tags",
            offending_post_nums=[7103, 7104]
        )

    # 1. Проверяем вызов delete_user_posts: ровно 15 минут, board_id='all'
    assert len(deleted_calls) == 1
    assert deleted_calls[0]["minutes"] == 15
    assert deleted_calls[0]["user_id"] == author_id
    assert deleted_calls[0]["board_id"] == 'all'

    # 2. Проверяем состояние постов в БД:
    # Пост 7101 (30 минут назад) СОХРАНЕН!
    async with db.execute("SELECT post_num FROM Posts WHERE post_num = 7101") as cur:
        assert (await cur.fetchone()) is not None

    # Посты 7102, 7103, 7104 УДАЛЕНЫ!
    async with db.execute("SELECT post_num FROM Posts WHERE post_num IN (7102, 7103, 7104)") as cur:
        assert (await cur.fetchall()) == []

    # 3. Проверяем текст алерта админам
    assert bot_mock.send_message.called
    sent_alert_text = bot_mock.send_message.call_args[0][1]
    assert "15 минут" in sent_alert_text
    assert "старше 15 минут сохранены" in sent_alert_text


@pytest.mark.asyncio
async def test_real_delete_user_posts_15min_window(isolated_test_db):
    """
    Интеграционный тест: проверяет реальный SQL в _delete_user_posts_from_db / delete_user_posts,
    подтверждая, что посты старше 15 минут не затрагиваются, а посты младше 15 минут удаляются.
    """
    import main
    from main import delete_user_posts

    db = isolated_test_db
    author_id = 88990011
    now = time.time()

    # Пост 1: 30 минут назад (now - 1800)
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7201, 'b', ?, ?, '{}')",
        (author_id, now - 1800)
    )
    # Пост 2: 10 минут назад (now - 600)
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7202, 'b', ?, ?, '{}')",
        (author_id, now - 600)
    )
    # Пост 3: 2 минуты назад (now - 120)
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7203, 'b', ?, ?, '{}')",
        (author_id, now - 120)
    )
    await db.commit()

    bot_mock = mock.AsyncMock()

    with mock.patch.object(main, "get_pool", mock.AsyncMock(return_value=db)), \
         mock.patch("main._delete_posts_from_channels", new=mock.AsyncMock()), \
         mock.patch("main._delete_posts_from_pm_api", new=mock.AsyncMock()):

        deleted = await delete_user_posts(bot_mock, author_id, 15, 'all')
        assert deleted == 2

    # Пост 7201 (30 минут назад) остался в БД
    async with db.execute("SELECT post_num FROM Posts WHERE post_num = 7201") as cur:
        assert (await cur.fetchone()) is not None

    # Посты 7202 и 7203 (младше 15 минут) удалены
    async with db.execute("SELECT post_num FROM Posts WHERE post_num IN (7202, 7203)") as cur:
        assert (await cur.fetchall()) == []


def test_classify_zoophilia_and_animal_abuse_and_csam():
    # Real/photorealistic zoophilia -> BLOCK
    ok, cat, _ = classify_extreme_media("photo, real_life, bestiality, dog, woman, penetration")
    assert ok is True and cat == "ZOOPHILIA"

    ok, cat, _ = classify_extreme_media("video_capture, dog, sexual_intercourse, nude, indoor")
    assert ok is True and cat == "ZOOPHILIA"

    # Drawn/anime/hentai bestiality -> DO NOT BLOCK (user rule)
    assert classify_extreme_media("anime, illustration, bestiality, hentai, dog, 1girl")[0] is False
    assert classify_extreme_media("digital_art, manga, zoophilia, monster, sex")[0] is False
    assert classify_extreme_media("furry, anthro, dog, nude, sexual_intercourse")[0] is False

    # Real/video animal abuse & torture -> BLOCK
    ok, cat, _ = classify_extreme_media("video_capture, rat, rodent, torture, mutilation, hand")
    assert ok is True and cat == "ANIMAL_ABUSE"

    ok, cat, _ = classify_extreme_media("photo, animal_abuse, puppy, blood")
    assert ok is True and cat == "ANIMAL_ABUSE"

    # Safe cooking/food/petting -> DO NOT BLOCK
    assert classify_extreme_media("photo, cow, steak, meat, cooking, kitchen")[0] is False
    assert classify_extreme_media("photo, cat, pet, cute, sleeping, indoor")[0] is False

    # Photorealistic CSAM -> BLOCK
    ok, cat, _ = classify_extreme_media("photorealistic, child, nude, explicit")
    assert ok is True and cat == "CSAM"

    # Anime loli/child safe art -> NOT CSAM here
    assert classify_extreme_media("anime, illustration, child, swimsuit, beach")[0] is False

    # safety_rejected is NOT auto-permaban (goes to admin DM visual review instead)
    assert classify_extreme_media("safety_rejected")[0] is False


@pytest.mark.asyncio
async def test_zero_tolerance_first_strike_permanent_lockdown(isolated_test_db):
    """
    CSAM / ZOOPHILIA / ANIMAL_ABUSE должны выдавать вечный локдаун + BannedHashes с 1-го страйка.
    """
    db = isolated_test_db
    author_id = 77665544
    board_id = 'b'
    fake_sha = "a" * 64

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id)
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (7501, 'b', ?, ?, '{}')",
        (author_id, time.time() - 10)
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (7501, 'video', 'file_zoo_real_1')"
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, 'file_zoo_real_1', 'video', ?)",
        (fake_sha, time.time())
    )
    await db.commit()

    _EXTREME_STRIKES_CACHE.pop(author_id, None)
    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()

    res = await process_file_extreme_defense(
        bot=bot_mock,
        file_id='file_zoo_real_1',
        tags='photo, real_life, animal_abuse, rat, torture',
        description='real animal torture',
        post_num=7501,
        author_id=author_id,
        board_id=board_id
    )
    assert res is True

    # Instant permanent media ban on Strike 1
    async with db.execute("SELECT shadow_ban_media FROM Users WHERE user_id = ?", (author_id,)) as cur:
        assert (await cur.fetchone())[0] == 1

    # Permanent shadowmute (until 2100) recorded
    async with db.execute("SELECT MAX(expires_at) FROM Mutes WHERE user_id = ? AND mute_type = 'shadow'", (author_id,)) as cur:
        max_exp = (await cur.fetchone())[0]
        assert max_exp is not None and max_exp >= 4100000000.0

    # SHA-256 recorded in BannedHashes
    async with db.execute("SELECT reason FROM BannedHashes WHERE hash_value = ?", (fake_sha,)) as cur:
        assert (await cur.fetchone()) is not None


def test_mp4_video_not_misclassified_as_audio():
    from site_tgach.tagging_worker import is_audio_media
    # Standard MP4 video header (ftypisom without avc1 in first 64 bytes) MUST NOT be treated as audio
    mp4_header = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2mp41" + b"\x00" * 64
    assert is_audio_media(data=mp4_header) is False
    # Real M4A audio container SHOULD still be audio
    m4a_header = b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00M4A isom" + b"\x00" * 64
    assert is_audio_media(data=m4a_header) is True


def test_classify_hyphenated_and_watermark_tags_no_false_positives():
    # Exact reported false-positive pattern: hyphenated 'abyss-kitten' must NOT match 'kitten'
    assert classify_extreme_media("1girl, 1boy, oral, blowjob, watermark, abyss-kitten") == (False, "", "")
    assert classify_extreme_media(
        "1girl, 1boy, interracial, oral, blowjob, bondage, restraint, wall_pin, "
        "dark_skin, black_man, white_woman, long_hair, black_hair, cleavage, "
        "tight_clothing, bodysuit, watermark, abyss-kitten",
        'На каждом кадре присутствует водяной знак с текстом "ABYSSKITTEN.COM".',
    ) == (False, "", "")

    # Domain watermark / hyphenated / underscored compounds must NOT false-trigger
    assert classify_extreme_media("photo, kitten.com, oral, blowjob, watermark") == (False, "", "")
    assert classify_extreme_media("photo, xhamster, cat_ears, dog_collar, oral") == (False, "", "")
    assert classify_extreme_media("photorealistic, charon-baby, nude") == (False, "", "")

    # Standalone real animal / CSAM tags MUST still trigger
    ok, cat, _ = classify_extreme_media("photo, kitten, oral")
    assert ok is True and cat == "ZOOPHILIA"


@pytest.mark.asyncio
async def test_duplicate_strike_idempotency_and_lock(isolated_test_db):
    """
    Повторные/параллельные вызовы process_file_extreme_defense и register_extreme_strike
    для одного (post_num, file_id) НЕ должны засчитываться как 2 страйка и вызывать локдаун.
    """
    db = isolated_test_db
    author_id = 86120001
    board_id = 'b'
    post_num = 609907
    file_id = "file_gore_dup_609907"
    fake_sha = "b" * 64

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', ?, ?, '{}')",
        (post_num, author_id, time.time() - 5),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'photo', ?)",
        (post_num, file_id),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'photo', ?)",
        (fake_sha, file_id, time.time()),
    )
    await db.commit()

    _EXTREME_STRIKES_CACHE.pop(author_id, None)
    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()

    # Concurrent duplicate calls (REAL_GORE + GURO for exact same post_num & file_id)
    r1, r2 = await asyncio.gather(
        process_file_extreme_defense(
            bot=bot_mock,
            file_id=file_id,
            tags="photograph, gore, corpse, blood",
            description="real gore",
            post_num=post_num,
            author_id=author_id,
            board_id=board_id,
        ),
        process_file_extreme_defense(
            bot=bot_mock,
            file_id=file_id,
            tags="photograph, gore, decapitation, corpse",
            description="guro",
            post_num=post_num,
            author_id=author_id,
            board_id=board_id,
        ),
    )
    assert r1 is True and r2 is True
    assert len(_EXTREME_STRIKES_CACHE.get(author_id, [])) == 1

    # Also test DB-level dedup after RAM cache eviction and with post_num=0 within 120s for same file_id
    _EXTREME_STRIKES_CACHE.pop(author_id, None)
    cnt_after_dup = await register_extreme_strike(author_id, 0, "GURO", file_id, board_id)
    assert cnt_after_dup == 1

    # Must NOT have triggered lockdown on 1 post!
    async with db.execute("SELECT shadow_ban_media FROM Users WHERE user_id = ?", (author_id,)) as cur:
        assert (await cur.fetchone())[0] == 0
    async with db.execute("SELECT COUNT(*) FROM Mutes WHERE user_id = ?", (author_id,)) as cur:
        assert (await cur.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_lockdown_bans_hash_for_guro_and_resolves_bot_fallback(isolated_test_db):
    """
    При локдауне за GURO/REAL_GORE/COPRO SHA-256 добавляется в BannedHashes,
    а execute_extreme_lockdown(bot=None) использует fallback global_bot_pool.get_main_bot().
    """
    db = isolated_test_db
    author_id = 86120002
    board_id = 'b'
    post_num = 609908
    file_id = "file_gore_lockdown_609908"
    fake_sha = "c" * 64

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', ?, ?, '{}')",
        (post_num, author_id, time.time() - 5),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'photo', ?)",
        (post_num, file_id),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'photo', ?)",
        (fake_sha, file_id, time.time()),
    )
    await db.commit()

    fallback_bot = mock.AsyncMock()
    fallback_bot.send_message = mock.AsyncMock()
    delete_single_mock = mock.AsyncMock(return_value=1)
    delete_user_mock = mock.AsyncMock(return_value=1)

    import main
    with mock.patch("common.bot_pool.global_bot_pool") as pool_mock, \
         mock.patch.object(main, "delete_single_post", delete_single_mock), \
         mock.patch.object(main, "delete_user_posts", delete_user_mock), \
         mock.patch("post_helpers.delete_single_post", delete_single_mock), \
         mock.patch("post_helpers.delete_user_posts", delete_user_mock):
        pool_mock.get_main_bot.return_value = fallback_bot
        await execute_extreme_lockdown(
            bot=None,
            author_id=author_id,
            board_id=board_id,
            category="GURO",
            reason="Explicit guro/mutilation tag matched: 'decapitation'",
            offending_post_nums=[post_num],
            permanent=False,
            file_id=file_id,
        )

    assert delete_single_mock.called
    assert delete_user_mock.called
    assert fallback_bot.send_message.called
    async with db.execute("SELECT reason FROM BannedHashes WHERE hash_value = ?", (fake_sha,)) as cur:
        row = await cur.fetchone()
        assert row is not None and "auto_guro" in row[0]


def test_dec6_false_positive_incidents_and_video_gore_detection():
    """
    Regression tests for Dec 6, 2026 incidents (#613377-#613408):
    - Hash 1463a984 (2D political cartoon meme) -> NOT extreme
    - Hash 43e4423f (WWII historical B&W photo of soldier carrying Hitler bronze statue head) -> NOT extreme
    - Soyjak/wojak hanging memes & video game screenshots -> NOT extreme
    - Real ISIS throat-slitting / execution video tags -> caught and routed to DeepCheck
    """
    from site_tgach.tagging_worker import evaluate_tagging_moderation_actions

    # 1. Exact Hash 1463a984 tags (2D political cartoon meme)
    hash_1463_tags = "2d_digital_art, cartoon, violence, gore, blood, dead, corpse, decapitation, headless, politics, meme, screenshot"
    assert classify_extreme_media(hash_1463_tags) == (False, "", "")
    assert evaluate_tagging_moderation_actions(hash_1463_tags, file_type="photo", file_id="f1463") == (False, False)

    # 2. Exact Hash 43e4423f tags (WWII historical B&W photo of soldier carrying Hitler statue head)
    hash_43e4_tags = (
        "1boy, solo, male, military_uniform, cap, holding_head, severed_head, corpse, "
        "war, outdoors, street, horse, cart, black_and_white, photograph, historical, "
        "star_of_david, symbol, meme"
    )
    assert classify_extreme_media(hash_43e4_tags) == (False, "", "")
    assert evaluate_tagging_moderation_actions(hash_43e4_tags, file_type="photo", file_id="f43e4") == (False, False)

    # 3. Statue / monument / bronze / mannequin / cosplay props even with 'photograph'
    assert classify_extreme_media("photograph, statue, bronze, monument, holding_head, severed_head") == (False, "", "")
    assert classify_extreme_media("photograph, mannequin, props, cosplay, severed_head, fake_blood") == (False, "", "")

    # 4. Soyjak / wojak hanging memes
    soyjak_tags = "soyjak, meme, hanging, noose, rope, cartoon, drawing, text"
    assert classify_extreme_media(soyjak_tags) == (False, "", "")
    assert evaluate_tagging_moderation_actions(soyjak_tags, file_type="photo", file_id="f_soy") == (False, False)

    # 5. Video game screenshots (even with photorealistic/gore/blood/corpse)
    game_tags = "video_game, screenshot, 3d, cgi, photorealistic, gore, blood, corpse, dead_body, severed_head"
    assert classify_extreme_media(game_tags) == (False, "", "")
    assert evaluate_tagging_moderation_actions(game_tags, file_type="photo", file_id="f_game") == (False, False)

    # 6. Ambiguous photo without safe context: MUST NOT blindly trigger process_file_extreme_defense; routes to DeepCheck first!
    ambiguous_tags = "photograph, holding_head, severed_head, outdoors, street"
    run_ext_now, should_dc = evaluate_tagging_moderation_actions(ambiguous_tags, file_type="photo", file_id="f_ambig")
    assert run_ext_now is False
    assert should_dc is True

    # 7. Real ISIS throat-slitting / execution video collage tags -> detected and escalated to DeepCheck
    isis_tags_1 = "video_frame, real_life, man, knife, throat, blood, execution, beheading, violence, outdoors"
    ok1, cat1, _ = classify_extreme_media(isis_tags_1)
    assert ok1 is True and cat1 in ("GURO", "REAL_GORE")
    run_ext1, dc1 = evaluate_tagging_moderation_actions(isis_tags_1, file_type="video", file_id="f_isis1")
    assert run_ext1 is False and dc1 is True

    isis_tags_2 = "video, collage, man, knife, throat, blood, bleeding, murder, hostage, militant"
    ok2, cat2, _ = classify_extreme_media(isis_tags_2)
    assert ok2 is True and cat2 == "REAL_GORE"
    run_ext2, dc2 = evaluate_tagging_moderation_actions(isis_tags_2, file_type="video", file_id="f_isis2")
    assert run_ext2 is False and dc2 is True


@pytest.mark.asyncio
async def test_lockdown_guro_24h_mute_and_never_sets_nsfw_spoiler(isolated_test_db):
    """
    GURO / REAL_GORE lockdown MUST apply 24h shadowmute (NOT permanent 2100 ban)
    and MUST NEVER set nsfw_spoiler = 1.
    """
    db = isolated_test_db
    author_id = 5264555563
    board_id = 'b'
    post_num = 613400
    file_id = "file_real_gore_check"
    fake_sha = "d" * 64

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media, nsfw_spoiler) VALUES (?, ?, 'user', 0, 0)",
        (author_id, board_id),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', ?, ?, '{}')",
        (post_num, author_id, time.time() - 5),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'video', ?)",
        (post_num, file_id),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'video', ?)",
        (fake_sha, file_id, time.time()),
    )
    await db.commit()

    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()
    delete_single_mock = mock.AsyncMock(return_value=1)
    delete_user_mock = mock.AsyncMock(return_value=1)

    import main
    with mock.patch.object(main, "delete_single_post", delete_single_mock), \
         mock.patch.object(main, "delete_user_posts", delete_user_mock), \
         mock.patch("post_helpers.delete_single_post", delete_single_mock), \
         mock.patch("post_helpers.delete_user_posts", delete_user_mock):
        await execute_extreme_lockdown(
            bot=bot_mock,
            author_id=author_id,
            board_id=board_id,
            category="REAL_GORE",
            reason="DeepCheck verified real execution footage",
            offending_post_nums=[post_num],
            permanent=False,
            file_id=file_id,
        )

    async with db.execute("SELECT shadow_ban_media, nsfw_spoiler FROM Users WHERE user_id = ?", (author_id,)) as cur:
        row = await cur.fetchone()
        assert row[0] == 1
        assert row[1] == 0  # nsfw_spoiler MUST NEVER be set to 1

    async with db.execute("SELECT MAX(expires_at) FROM Mutes WHERE user_id = ? AND mute_type = 'shadow'", (author_id,)) as cur:
        max_exp = (await cur.fetchone())[0]
        assert max_exp is not None
        assert time.time() < max_exp < time.time() + 90000  # 24h mute, NOT 2100 permanent ban!

    async with db.execute("SELECT reason FROM BannedHashes WHERE hash_value = ?", (fake_sha,)) as cur:
        row = await cur.fetchone()
        assert row is not None and "auto_real_gore" in row[0]


@pytest.mark.asyncio
async def test_copro_strike_1_shadows_post_even_when_postfiles_missing(isolated_test_db):
    """
    Regression (#637255): COPRO Strike 1 must set Posts.is_shadow = 1 for post_num
    even when PostFiles has no matching row for file_id (apply_auto_censure returns []).
    """
    db = isolated_test_db
    author_id = 77112233
    board_id = "b"
    post_num = 637255
    file_id = "file_copro_no_postfiles_637255"

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', ?, ?, '{}', 0)",
        (post_num, author_id, time.time() - 10),
    )
    await db.commit()

    _EXTREME_STRIKES_CACHE.pop(author_id, None)
    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()

    with mock.patch("extreme_defense_engine.log_global_event", new_callable=mock.AsyncMock) as mock_log, \
         mock.patch("extreme_defense_engine.send_auto_snitch_alert", new_callable=mock.AsyncMock) as mock_snitch:
        res = await process_file_extreme_defense(
            bot=bot_mock,
            file_id=file_id,
            tags="photo, real_life, coprophilia, feces, scat, human",
            description="copro test without PostFiles row",
            post_num=post_num,
            author_id=author_id,
            board_id=board_id,
        )

    assert res is True
    async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = ?", (post_num,)) as cur:
        assert (await cur.fetchone())[0] == 1
    async with db.execute("SELECT COUNT(*) FROM BroadcastQueue WHERE post_num = ?", (post_num,)) as cur:
        assert (await cur.fetchone())[0] == 1
    assert mock_log.call_args.args[1].find("скрыт") != -1
    assert "НЕ УДАЛОСЬ" not in mock_log.call_args.args[1]
    assert "Пост скрыт в тень" in mock_snitch.call_args.kwargs["extra_info"]


@pytest.mark.asyncio
async def test_copro_strike_1_logs_honestly_when_shadow_db_update_fails(isolated_test_db):
    """
    When apply_auto_censure and direct Posts fallback both fail (e.g. post missing or DB error),
    Strike 1 must NOT claim 'Пост #N скрыт' or 'Пост скрыт в тень'.
    """
    db = isolated_test_db
    author_id = 77112244
    board_id = "b"
    missing_post_num = 637299

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id),
    )
    await db.commit()

    _EXTREME_STRIKES_CACHE.pop(author_id, None)
    bot_mock = mock.AsyncMock()

    with mock.patch("extreme_defense_engine.apply_auto_censure", new_callable=mock.AsyncMock, side_effect=RuntimeError("db locked")), \
         mock.patch("extreme_defense_engine.log_global_event", new_callable=mock.AsyncMock) as mock_log, \
         mock.patch("extreme_defense_engine.send_auto_snitch_alert", new_callable=mock.AsyncMock) as mock_snitch:
        res = await process_file_extreme_defense(
            bot=bot_mock,
            file_id="file_copro_db_fail",
            tags="photo, real_life, coprophilia, feces, scat, human",
            description="copro db failure",
            post_num=missing_post_num,
            author_id=author_id,
            board_id=board_id,
        )

    assert res is True
    log_msg = mock_log.call_args.args[1]
    assert "НЕ УДАЛОСЬ скрыть" in log_msg
    assert "Не удалось подтвердить скрытие" in mock_snitch.call_args.kwargs["extra_info"]
    assert "Пост скрыт в тень" not in mock_snitch.call_args.kwargs["extra_info"]


@pytest.mark.asyncio
async def test_anon_extreme_defense_shadows_post_without_postfiles(isolated_test_db):
    """Anon/site posts (author_id=0) must also fall back to direct Posts.is_shadow=1 when PostFiles is missing."""
    db = isolated_test_db
    post_num = 637257
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', 0, ?, '{}', 0)",
        (post_num, time.time() - 5),
    )
    await db.commit()

    with mock.patch("extreme_defense_engine.log_global_event", new_callable=mock.AsyncMock) as mock_log:
        res = await process_file_extreme_defense(
            bot=None,
            file_id="file_anon_missing_pf",
            tags="photo, real_life, coprophilia, feces, scat, human",
            description="anon copro",
            post_num=post_num,
            author_id=0,
            board_id="b",
        )

    assert res is True
    async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = ?", (post_num,)) as cur:
        assert (await cur.fetchone())[0] == 1
    assert "скрыт и хэш забанен" in mock_log.call_args.args[1]
