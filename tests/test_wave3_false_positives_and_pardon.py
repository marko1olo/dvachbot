# -*- coding: utf-8 -*-
import builtins
import json
import sys
import time
from types import SimpleNamespace
from unittest import mock

import pytest
from aiogram import types
from aiogram.types import Chat, User

import admin_manager
from extreme_defense_engine import (
    ZERO_TOLERANCE_CATEGORIES,
    _strip_negated_clauses,
    _strip_negated_tags,
    classify_extreme_media,
    execute_extreme_lockdown,
)
from shared_state import board_data, messages_storage
from site_tgach.admin_config import ADMIN_IDS
import site_tgach.security as site_security


def test_negation_guards_prevent_false_positives_and_keep_real_violations():
    # Helper sanity checks
    assert "bestiality" not in _strip_negated_clauses("no bestiality in this image")
    assert "zoophilia" not in _strip_negated_clauses("not zoophilia, just pets")
    assert "animal abuse" not in _strip_negated_clauses("without animal abuse")
    assert "зоофилии" not in _strip_negated_clauses("без зоофилии и жестокости")
    assert "жестокого обращения" not in _strip_negated_clauses("нет жестокого обращения с животными")
    assert _strip_negated_tags("photo, no_bestiality, no_gore, dog") == "photo, dog"

    # Negated prose descriptions MUST NOT trigger extreme categories
    assert classify_extreme_media(
        "photo, dog, outdoors",
        "Two pets playing together. No bestiality, no animal abuse, no gore.",
    ) == (False, "", "")
    assert classify_extreme_media(
        "video, dog, park",
        "Not zoophilia and without animal cruelty. Completely harmless clip.",
    ) == (False, "", "")
    assert classify_extreme_media(
        "video, cat, indoor",
        "Обычное видео, без зоофилии, нет жестокого обращения с животными.",
    ) == (False, "", "")
    assert classify_extreme_media(
        "photo, real_life, no_gore, no_animal_abuse, no_bestiality, hospital, dog",
        "без гуро и без зоофилии",
    ) == (False, "", "")
    assert classify_extreme_media(
        "video, dog, outdoors",
        "This video does not contain animal abuse or zoophilia.",
    ) == (False, "", "")

    # Positive violations following a negation or uncertainty MUST still be caught
    ok, cat, _ = classify_extreme_media("photo, no_watermark, bestiality, dog, woman")
    assert ok is True and cat == "ZOOPHILIA"

    ok, cat, _ = classify_extreme_media("photo, dog, woman, no watermark, oral or anal")
    assert ok is True and cat == "ZOOPHILIA"

    ok, cat, _ = classify_extreme_media(
        "photo, real_life, dog",
        "No gore. However, real bestiality with a dog is depicted.",
    )
    assert ok is True and cat == "ZOOPHILIA"

    ok, cat, _ = classify_extreme_media(
        "photo, puppy",
        "not a cartoon, animal_abuse is clearly happening",
    )
    assert ok is True and cat == "ANIMAL_ABUSE"

    ok, cat, _ = classify_extreme_media(
        "photo, puppy",
        "not sure if animal abuse or accident",
    )
    assert ok is True and cat == "ANIMAL_ABUSE"


def test_animal_on_animal_mating_vs_real_human_bestiality():
    # Pure animal-on-animal mating (CgACAgQAAxkBEbkg pattern) -> NOT ZOOPHILIA
    assert classify_extreme_media("video, dog, animal_sex, mating") == (False, "", "")
    assert classify_extreme_media("video, dog, animal_sex, mating, two_dogs, penetration") == (False, "", "")
    assert classify_extreme_media(
        "video, dog, animal_sex, mating, penis",
        "Двух собак засняли за спариванием на улице, без людей и без зоофилии.",
    ) == (False, "", "")
    assert classify_extreme_media(
        "video, animal_sex, dog",
        "Two animals mating in nature; no humans present.",
    ) == (False, "", "")

    # Real human + animal or explicit human-bestiality tag -> STRICT ZOOPHILIA
    for tags, desc in [
        ("video, dog, animal_sex, mating, woman", ""),
        ("video, dog, animal_sex, mating", "мужчина рядом участвует"),
        ("video, bestiality, dog, mating", ""),
        ("video, zoophilia, dog, two_dogs", ""),
        ("video, interspecies_real, dog, mating", ""),
        ("photo, real_life, bestiality, dog, woman, penetration", ""),
    ]:
        ok, cat, _ = classify_extreme_media(tags, desc)
        assert ok is True and cat == "ZOOPHILIA", f"Expected ZOOPHILIA for ({tags!r}, {desc!r})"


def test_whale_carcass_necropsy_vs_real_animal_abuse():
    # Documentary dead carcass / necropsy (CgACAgQAAxkBEZsY pattern) -> NOT ANIMAL_ABUSE
    assert classify_extreme_media(
        "video, whale, carcass, necropsy, decomposition, gore, viscera, internal_organs"
    ) == (False, "", "")
    assert classify_extreme_media(
        "photo, stranded, dead_whale, biological_hazard, blood, exposed_guts"
    ) == (False, "", "")
    assert classify_extreme_media(
        "video, animal, whale, viscera, mutilation",
        "Научное вскрытие туши мертвого кита на берегу, ветеринарная служба.",
    ) == (False, "", "")

    # Explicit animal abuse/torture MUST still trigger even with carcass keywords
    ok, cat, _ = classify_extreme_media("video, carcass, dog, animal_abuse, viscera")
    assert ok is True and cat == "ANIMAL_ABUSE"

    ok, cat, _ = classify_extreme_media("video, carcass, dog, torture, blood")
    assert ok is True and cat == "ANIMAL_ABUSE"


def test_art_game_satire_mythology_and_copro_exclusions_preserve_guro_contract():
    # Non-photorealistic animal abuse in art/games/satire/mythology -> NOT ANIMAL_ABUSE
    assert classify_extreme_media("anime, illustration, animal_abuse, dog") == (False, "", "")
    assert classify_extreme_media("video_game, gameplay, animal_cruelty, dragon") == (False, "", "")
    assert classify_extreme_media("meme, satire, animal_abuse, cartoon") == (False, "", "")
    assert classify_extreme_media("mythology, goddess, animal_torture, painting") == (False, "", "")

    # Photorealistic animal abuse CANNOT hide behind an anime tag
    ok, cat, _ = classify_extreme_media("photo, real_life, anime, animal_abuse, dog")
    assert ok is True and cat == "ANIMAL_ABUSE"

    # 2D anime / game copro (Dec 22 8983482049 pattern) -> NOT COPRO
    assert classify_extreme_media("anime, 2d, coprophilia, scat, defecation, 1girl") == (False, "", "")
    assert classify_extreme_media("video_game, screenshot, scat, feces, human") == (False, "", "")

    # Photorealistic copro MUST still trigger even with anime tag
    ok, cat, _ = classify_extreme_media("photo, real_life, anime, coprophilia, scat")
    assert ok is True and cat == "COPRO"

    # Preserve existing contract from tests/test_extreme_defense_engine.py
    ok, cat, _ = classify_extreme_media("anime, guro, blood, dark, horror")
    assert ok is True and cat == "GURO"


def test_war_combat_drone_footage_vs_real_execution():
    # War / drone / thermal / news footage (BAACAgIAAxkBEXaP, BAACAgIAAxkBEacI) -> NOT REAL_GORE
    assert classify_extreme_media(
        "video_frame, drone_footage, thermal_imaging, combat, war, gore, corpse, wound"
    ) == (False, "", "")
    assert classify_extreme_media(
        "video, military, infantry, battlefield, news, documentary, gore, dead_body, bleeding"
    ) == (False, "", "")
    assert classify_extreme_media(
        "video, documentary, autopsy, corpse"
    ) == (False, "", "")

    # Explicit execution / beheading / throat-slitting / dismemberment / viscera / snuff MUST still trigger
    for tags in [
        "video, war, military, execution, beheading, blood",
        "video, drone_footage, combat, throat_slit, blood, murder",
        "video, combat, knife, throat, blood, hostage",
        "video, documentary, autopsy, viscera, corpse",
        "video, military, dismemberment, gore, corpse",
        "video, war, snuff, corpse, blood",
    ]:
        ok, cat, _ = classify_extreme_media(tags)
        assert ok is True and cat in ("REAL_GORE", "GURO"), f"Expected REAL_GORE/GURO for {tags!r}"


def test_csam_stays_strict_zero_tolerance():
    assert {"CSAM", "ZOOPHILIA", "ANIMAL_ABUSE"}.issubset(ZERO_TOLERANCE_CATEGORIES)
    ok, cat, _ = classify_extreme_media("photorealistic, child, nude, explicit")
    assert ok is True and cat == "CSAM"
    ok_real, cat_real, _ = classify_extreme_media("csam, real_photo")
    assert ok_real is True and cat_real == "CSAM"
    # Рисованное аниме/лоли без реальной съёмки и тоддлеров больше не триггерит CSAM
    ok_drawn, cat_drawn, _ = classify_extreme_media("csam, anime, illustration")
    assert (ok_drawn, cat_drawn) == (False, "")
    # Рисованный тоддлер классифицируется отдельно (DRAWN_CSAM, без 1-strike пермабана)
    ok_toddler, cat_toddler, _ = classify_extreme_media("anime, toddler, nude, sex")
    assert (ok_toddler, cat_toddler) == (True, "DRAWN_CSAM")
    assert "DRAWN_CSAM" not in ZERO_TOLERANCE_CATEGORIES


@pytest.mark.asyncio
async def test_execute_extreme_lockdown_non_perm_wording_and_no_site_main_import(isolated_test_db):
    db = isolated_test_db
    author_id = 66112233
    board_id = "b"
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media, nsfw_spoiler) VALUES (?, ?, 'user', 0, 0)",
        (author_id, board_id),
    )
    await db.commit()

    logged_events = []

    async def fake_log(source, msg):
        logged_events.append((source, msg))

    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()

    orig_import = builtins.__import__
    bot_main_import_attempts = []

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "main":
            bot_main_import_attempts.append(name)
            raise AssertionError("execute_extreme_lockdown MUST NOT import bot 'main' inside site_tgach context!")
        return orig_import(name, globals, locals, fromlist, level)

    fake_site_main = SimpleNamespace(__name__="site_tgach.main")
    saved_main = sys.modules.pop("main", None)
    saved_site_main = sys.modules.get("site_tgach.main")
    sys.modules["site_tgach.main"] = fake_site_main
    try:
        with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", side_effect=fake_log), \
             mock.patch("post_helpers.delete_user_posts", new=mock.AsyncMock(return_value=0)), \
             mock.patch("post_helpers.delete_single_post", new=mock.AsyncMock(return_value=0)), \
             mock.patch.object(builtins, "__import__", side_effect=guarded_import):
            await execute_extreme_lockdown(
                bot=bot_mock,
                author_id=author_id,
                board_id=board_id,
                category="COPRO",
                reason="Test non-perm lockdown",
                offending_post_nums=[123],
                permanent=False,
            )
    finally:
        if saved_main is not None:
            sys.modules["main"] = saved_main
        if saved_site_main is None:
            sys.modules.pop("site_tgach.main", None)
        else:
            sys.modules["site_tgach.main"] = saved_site_main

    assert bot_main_import_attempts == []

    media_logs = [m for _, m in logged_events if "AUTO-MEDIA_TOGGLE" in m]
    assert len(media_logs) == 1
    assert "навсегда" not in media_logs[0]
    assert "NSFW" not in media_logs[0]

    assert bot_mock.send_message.called
    alert_text = bot_mock.send_message.call_args[0][1]
    assert "(>=2 страйков за 48ч)" in alert_text
    assert "(>2 постов)" not in alert_text
    assert "24 часа" in alert_text


@pytest.mark.asyncio
async def test_snitch_pardon_restores_post_unbans_hash_and_exact_ip_token(isolated_test_db):
    db = isolated_test_db
    admin_id = next(iter(ADMIN_IDS))
    target_id = 33445566
    other_id = 33445599
    board_id = "b"
    post_num = 81001
    other_post_num = 81002
    file_id = "fid_pardon_81001"
    other_file_id = "fid_other_81002"
    sha_full = "e" * 64 + "_extra"
    sha_base = "e" * 64
    other_sha = "f" * 64
    target_ip = "198.51.100.1"
    similar_ip = "198.51.100.10"
    unrelated_ip = "203.0.113.5"

    await db.execute(
        "INSERT INTO Users (user_id, board_id, status, cursed_until, shadow_ban_media) VALUES (?, ?, 'banned', ?, 1)",
        (target_id, board_id, int(time.time() + 3600)),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow, ip) VALUES (?, ?, ?, ?, ?, 1, ?)",
        (post_num, board_id, target_id, time.time(), json.dumps({"type": "photo", "is_censored": True}), target_ip),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'photo', ?)",
        (post_num, file_id),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'photo', ?)",
        (sha_full, file_id, time.time()),
    )
    await db.execute(
        "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'auto_test')",
        (sha_base,),
    )
    await db.execute(
        "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'auto_test')",
        (sha_full,),
    )

    # Another user's post/hash (must NOT be touched)
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow, ip) VALUES (?, ?, ?, ?, ?, 1, ?)",
        (other_post_num, board_id, other_id, time.time(), json.dumps({"type": "photo", "is_censored": True}), similar_ip),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'photo', ?)",
        (other_post_num, other_file_id),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'photo', ?)",
        (other_sha, other_file_id, time.time()),
    )
    await db.execute(
        "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'auto_other')",
        (other_sha,),
    )
    await db.execute(
        "INSERT INTO SystemSettings (key, value) VALUES ('ip_blacklist', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"{target_ip},{similar_ip},{unrelated_ip},127.0.0.1",),
    )
    await db.commit()

    site_security.IP_BAN_LIST[target_ip] = 4102444800.0
    site_security.IP_BAN_LIST[similar_ip] = 4102444800.0
    site_security.IP_BAN_LIST["127.0.0.1"] = 4102444800.0
    messages_storage[post_num] = {"content": {"type": "photo", "is_censored": True}}
    board_data.setdefault(board_id, {}).setdefault("users", {"banned": set(), "active": set()})

    cb = mock.AsyncMock(spec=types.CallbackQuery)
    cb.bot = mock.AsyncMock()
    cb.from_user = User(id=admin_id, is_bot=False, first_name="Admin", username="mod_root")
    cb.data = f"snitch:pardon:{target_id}:{board_id}:{post_num}"
    cb.answer = mock.AsyncMock()
    cb.message = mock.AsyncMock(spec=types.Message)
    cb.message.chat = Chat(id=admin_id, type="private")
    cb.message.html_text = "🚨 <b>АВТОСТУКАЧ</b>\n<i>Выберите действие одной кнопкой:</i>"
    cb.message.text = "АВТОСТУКАЧ"
    cb.message.edit_text = mock.AsyncMock()

    try:
        with mock.patch("admin_manager.is_admin", return_value=True), \
             mock.patch("common.database.remove_global_mute", new=mock.AsyncMock()), \
             mock.patch("common.database.add_or_activate_user", new=mock.AsyncMock()), \
             mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("admin_manager.get_pool", return_value=db):
            await admin_manager.handle_snitch_callback(cb)

        # Post restored in DB & RAM
        async with db.execute("SELECT is_shadow, content FROM Posts WHERE post_num = ?", (post_num,)) as cur:
            row = await cur.fetchone()
            assert row[0] == 0
            assert json.loads(row[1])["is_censored"] is False
        assert messages_storage[post_num]["content"]["is_censored"] is False

        # BannedHashes removed for pardoned post only
        async with db.execute("SELECT hash_value FROM BannedHashes") as cur:
            remaining_hashes = {r[0] for r in await cur.fetchall()}
        assert sha_base not in remaining_hashes
        assert sha_full not in remaining_hashes
        assert other_sha in remaining_hashes

        # Exact IP token removed from IP_BAN_LIST and SystemSettings['ip_blacklist']
        assert target_ip not in site_security.IP_BAN_LIST
        assert similar_ip in site_security.IP_BAN_LIST
        assert "127.0.0.1" in site_security.IP_BAN_LIST

        async with db.execute("SELECT value FROM SystemSettings WHERE key = 'ip_blacklist'") as cur:
            bl_tokens = [t.strip() for t in (await cur.fetchone())[0].split(",") if t.strip()]
        assert bl_tokens == [similar_ip, unrelated_ip, "127.0.0.1"]

        # Ownership check: mismatched target_id/post_num must NOT restore other user's post or unban other_sha
        cb.data = f"snitch:pardon:{target_id}:{board_id}:{other_post_num}"
        with mock.patch("admin_manager.is_admin", return_value=True), \
             mock.patch("common.database.remove_global_mute", new=mock.AsyncMock()), \
             mock.patch("common.database.add_or_activate_user", new=mock.AsyncMock()), \
             mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("admin_manager.get_pool", return_value=db):
            await admin_manager.handle_snitch_callback(cb)

        async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = ?", (other_post_num,)) as cur:
            assert (await cur.fetchone())[0] == 1
        async with db.execute("SELECT hash_value FROM BannedHashes WHERE hash_value = ?", (other_sha,)) as cur:
            assert (await cur.fetchone()) is not None
        assert similar_ip in site_security.IP_BAN_LIST
    finally:
        site_security.IP_BAN_LIST.pop(target_ip, None)
        site_security.IP_BAN_LIST.pop(similar_ip, None)
        site_security.IP_BAN_LIST.pop("127.0.0.1", None)
        messages_storage.pop(post_num, None)


@pytest.mark.asyncio
async def test_snitch_pardon_preserves_loopback_ips(isolated_test_db):
    db = isolated_test_db
    admin_id = next(iter(ADMIN_IDS))
    target_id = 33445577
    board_id = "b"
    for idx, loopback in enumerate(("127.0.0.1", "::1", "::ffff:127.0.0.1"), start=1):
        p_num = 81100 + idx
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow, ip) VALUES (?, ?, ?, ?, '{}', 1, ?)",
            (p_num, board_id, target_id, time.time(), loopback),
        )
        site_security.IP_BAN_LIST[loopback] = 4102444800.0
    await db.execute(
        "INSERT INTO SystemSettings (key, value) VALUES ('ip_blacklist', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        ("127.0.0.1,::1,::ffff:127.0.0.1",),
    )
    await db.commit()

    try:
        for idx, loopback in enumerate(("127.0.0.1", "::1", "::ffff:127.0.0.1"), start=1):
            p_num = 81100 + idx
            cb = mock.AsyncMock(spec=types.CallbackQuery)
            cb.bot = mock.AsyncMock()
            cb.from_user = User(id=admin_id, is_bot=False, first_name="Admin", username="mod_root")
            cb.data = f"snitch:pardon:{target_id}:{board_id}:{p_num}"
            cb.answer = mock.AsyncMock()
            cb.message = mock.AsyncMock(spec=types.Message)
            cb.message.chat = Chat(id=admin_id, type="private")
            cb.message.html_text = "🚨 <b>АВТОСТУКАЧ</b>"
            cb.message.text = "АВТОСТУКАЧ"
            cb.message.edit_text = mock.AsyncMock()

            with mock.patch("admin_manager.is_admin", return_value=True), \
                 mock.patch("common.database.remove_global_mute", new=mock.AsyncMock()), \
                 mock.patch("common.database.add_or_activate_user", new=mock.AsyncMock()), \
                 mock.patch("extreme_defense_engine.get_pool", return_value=db), \
                 mock.patch("admin_manager.get_pool", return_value=db):
                await admin_manager.handle_snitch_callback(cb)

            assert loopback in site_security.IP_BAN_LIST
        async with db.execute("SELECT value FROM SystemSettings WHERE key = 'ip_blacklist'") as cur:
            assert (await cur.fetchone())[0] == "127.0.0.1,::1,::ffff:127.0.0.1"
    finally:
        for loopback in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            site_security.IP_BAN_LIST.pop(loopback, None)


@pytest.mark.asyncio
async def test_snitch_pardon_cleans_banned_hash_even_after_post_deleted(isolated_test_db):
    db = isolated_test_db
    admin_id = next(iter(ADMIN_IDS))
    target_id = 44556688
    post_num = 91500
    fid_fp = "fid_fp_deleted_post"
    sha_fp = "f" * 64
    sha_other = "e" * 64

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media, active_items) VALUES (?, 'b', 'user', 1, ?)",
        (target_id, json.dumps({"extreme_strikes": [{"post_num": post_num, "category": "ANIMAL_ABUSE", "file_id": fid_fp, "ts": time.time()}]})),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'photo', ?)",
        (sha_fp, fid_fp, time.time()),
    )
    await db.execute(
        "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'fp')",
        (sha_fp,),
    )
    await db.execute(
        "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'real')",
        (sha_other,),
    )
    await db.commit()

    cb = mock.AsyncMock(spec=types.CallbackQuery)
    cb.bot = mock.AsyncMock()
    cb.from_user = User(id=admin_id, is_bot=False, first_name="Admin", username="mod_root")
    cb.data = f"snitch:pardon:{target_id}:b:{post_num}"
    cb.answer = mock.AsyncMock()
    cb.message = mock.AsyncMock(spec=types.Message)
    cb.message.chat = Chat(id=admin_id, type="private")
    cb.message.html_text = "🚨 <b>АВТО-ЗАЩИТА</b>"
    cb.message.text = "АВТО-ЗАЩИТА"
    cb.message.edit_text = mock.AsyncMock()

    with mock.patch("admin_manager.is_admin", return_value=True), \
         mock.patch("common.database.remove_global_mute", new=mock.AsyncMock()), \
         mock.patch("common.database.add_or_activate_user", new=mock.AsyncMock()), \
         mock.patch("extreme_defense_engine.get_pool", return_value=db), \
         mock.patch("admin_manager.get_pool", return_value=db):
        await admin_manager.handle_snitch_callback(cb)

    async with db.execute("SELECT hash_value FROM BannedHashes") as cur:
        hashes = {r[0] for r in await cur.fetchall()}
    assert sha_fp not in hashes
    assert sha_other in hashes


def test_extreme_classifier_sculpture_game_war_and_negated_tag_guards():
    """Sculptures/games/negated tags must not false-trigger CSAM, ANIMAL_ABUSE, or GURO."""
    assert classify_extreme_media("photorealistic, child, statue, nude") == (False, "", "")
    assert classify_extreme_media("unreal_engine, game, child, nude") == (False, "", "")
    ok_real, cat_real, _ = classify_extreme_media("photorealistic, child, nude, explicit")
    assert ok_real is True and cat_real == "CSAM"

    assert classify_extreme_media("sculpture, dog, severed_head") == (False, "", "")
    assert classify_extreme_media("statue, war, battlefield, decapitation") == (False, "", "")
    assert classify_extreme_media("dog and no animal_abuse, wound") == (False, "", "")
