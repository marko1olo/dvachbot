import asyncio
import pytest
import time
from unittest.mock import AsyncMock, MagicMock, patch
from aiogram.exceptions import TelegramRetryAfter
from common.spam_filter import (
    check_link_or_ad_spam,
    check_text_copro_flood,
    evaluate_message_for_autoshadowmute,
    _bayan_tracker,
    _user_request_timestamps,
    _user_media_burst_tracker,
    _board_recent_wall_of_texts,
    clear_in_memory_shadow_mutes,
)
from main import RAID_LOCKDOWN_THRESHOLD, _delete_posts_from_pm_api, _delete_message_with_retries
from combat_moderation_engine import _TARGET_PAIR_LAST_ATTACK, record_combat_attack, save_combat_cooldowns

def test_spam_filter_immunity_removed():
    # Established users (>= 20 posts) must NOT be muted for bare conversational '1xbet',
    # but MUST still be blocked when a promo hook is present (even with > 50 posts),
    # and newbies (< 20 posts) posting short bare '1xbet' drops are still caught.
    user_id = 12345
    posts_count = 100

    # Bare conversational mention by established user -> allowed
    is_spam, reason = check_link_or_ad_spam(user_id, "b", "1xbet", posts_count=posts_count)
    assert is_spam is False, "Bare conversational '1xbet' by established user should not trigger mute"

    # Scam with promo hook -> STILL detected even for user with > 50 posts
    is_spam, reason = check_link_or_ad_spam(
        user_id, "b", "Забирай бонус на 1xbet по промокоду WIN https://1x.scam", posts_count=posts_count
    )
    assert is_spam is True, "1xbet promo with hook should be detected even for user with > 50 posts"

    # Short bare '1xbet' from untrusted newbie (< 20 posts) -> still blocked
    is_spam, reason = check_link_or_ad_spam(user_id, "b", "1xbet", posts_count=5)
    assert is_spam is True, "Short bare '1xbet' from newbie should still be flagged"

    # Invite link -> detected even for user with > 50 posts
    is_spam, reason = check_link_or_ad_spam(user_id, "b", "t.me/+invite_link", posts_count=posts_count)
    assert is_spam is True, "Invite link should be detected even for user with > 50 posts"

def test_copro_flood_threshold():
    # 4 roots should NOT trigger now (threshold raised to 5)
    text = "калл говно дрист срак" # 4 roots
    is_flood, reason = check_text_copro_flood(text)
    assert is_flood is False, "4 roots should NOT trigger copro flood"
    
    # 5 roots SHOULD trigger
    text = "калл говно дрист срак говнон"
    is_flood, reason = check_text_copro_flood(text)
    assert is_flood is True, "5 roots SHOULD trigger copro flood"

def test_raid_lockdown_threshold():
    assert RAID_LOCKDOWN_THRESHOLD == 12, "Raid lockdown threshold should be 12"

def test_combat_persistency():
    # Clear and set attack
    _TARGET_PAIR_LAST_ATTACK.clear()
    record_combat_attack(1, 2, 'partyvan')
    assert (1, 2) in _TARGET_PAIR_LAST_ATTACK
    
    # Simulate restart by clearing memory and loading
    _TARGET_PAIR_LAST_ATTACK.clear()
    from combat_moderation_engine import load_combat_cooldowns
    load_combat_cooldowns()
    assert (1, 2) in _TARGET_PAIR_LAST_ATTACK, "Cooldown should be persistent"

def test_conversational_betting_story_not_false_positive():
    user_id = 5264555563
    posts_count = 100
    story = "Это всё наркомания и саморазрушение, что видеоигры, что ставки на спорт. Не проебите свою жизнь пока не поздно."
    is_spam, reason = check_link_or_ad_spam(user_id, "b", story, posts_count=posts_count)
    assert is_spam is False, "Conversational life story discussing betting must not be flagged as ad scam"

    # Quoting the story should also not trigger
    quote = ">>12345 Это всё наркомания и саморазрушение, что видеоигры, что ставки на спорт.\nСогласен с аноном выше."
    is_spam, reason = check_link_or_ad_spam(7547199874, "b", quote, posts_count=posts_count)
    assert is_spam is False, "Quoting post discussing betting must not trigger ad scam"

    # Real betting ad with promo code / channel hook must still be flagged
    real_ad = "Ставки на спорт и легкий заработок! Забирай фрибет по промокоду WINNER"
    is_spam, reason = check_link_or_ad_spam(user_id, "b", real_ad, posts_count=posts_count)
    assert is_spam is True, "Real promo with call-to-action hooks must be flagged"

def test_casino_allowed_because_bot_has_casino():
    user_id = 5264555563
    posts_count = 100
    casino_messages = [
        "казино",
        "онлайн-казино",
        "погнали крутить казино в боте",
        "казино вулкан наебалово",
        "вавада и 1win",
        "проиграл 50000 шекелей в казино",
        "поднял джекпот в казино",
        "Поднимай бабло в 1win и казино вулкан вавада",
    ]
    for msg in casino_messages:
        is_spam, reason = check_link_or_ad_spam(user_id, "b", msg, posts_count=posts_count)
        assert is_spam is False, f"Casino mention '{msg}' must NOT trigger spam filter (bot has its own casino)"


def test_single_word_govna_never_triggers_copro_mute():
    """Single-word 'говна' or casual sentence mentioning 'говна' must NEVER trigger copro flood."""
    assert check_text_copro_flood("говна") == (False, "")
    assert check_text_copro_flood("за слова говна дает мут") == (False, "")
    assert check_text_copro_flood("это кусок говна а не код") == (False, "")


@pytest.mark.asyncio
async def test_two_different_media_mp4_do_not_trigger_autoshadowmute():
    """
    Sending two different MP4/media files consecutively (even with long file_ids >= 100 chars
    or file_ids containing digit sequences like 89xxxxxxxxx) must NEVER trigger auto-shadowmute.
    """
    uid1 = 910001
    uid2 = 910002
    for u in (uid1, uid2):
        clear_in_memory_shadow_mutes(u)
        _bayan_tracker.pop(u, None)
        _user_request_timestamps.pop(u, None)
        _user_media_burst_tracker.pop(u, None)
    _board_recent_wall_of_texts.clear()

    base_ts = 1796000000.0
    long_fid_1 = "BAACAgIAAxkBAAIBZG" + ("A" * 60) + "89161234567" + ("B" * 20)
    long_fid_2 = "CgACAgIAAxkBAAIBZH" + ("C" * 60) + "89169998877" + ("D" * 20)

    with patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.database.apply_shadow_mute", new=AsyncMock()) as mock_mute:
        # Account 1: 2 different MP4s in a row
        m1, r1, _ = await evaluate_message_for_autoshadowmute(
            user_id=uid1, board_id="b", content=long_fid_1,
            msg_type="video", raw_content_type="video",
            file_unique_id="AgAD_mp4_1", file_id=long_fid_1,
            now_ts=base_ts, posts_count=5
        )
        m2, r2, _ = await evaluate_message_for_autoshadowmute(
            user_id=uid1, board_id="b", content=long_fid_2,
            msg_type="animation", raw_content_type="animation",
            file_unique_id="AgAD_mp4_2", file_id=long_fid_2,
            now_ts=base_ts + 1.0, posts_count=5
        )
        assert not m1, f"Media 1 triggered mute: {r1}"
        assert not m2, f"Media 2 triggered mute: {r2}"

        # Account 2: ONLY those 2 different MP4s
        m3, r3, _ = await evaluate_message_for_autoshadowmute(
            user_id=uid2, board_id="b", content=long_fid_1,
            msg_type="video", raw_content_type="video",
            file_unique_id="AgAD_mp4_1", file_id=long_fid_1,
            now_ts=base_ts + 5.0, posts_count=5
        )
        m4, r4, _ = await evaluate_message_for_autoshadowmute(
            user_id=uid2, board_id="b", content=long_fid_2,
            msg_type="animation", raw_content_type="animation",
            file_unique_id="AgAD_mp4_2", file_id=long_fid_2,
            now_ts=base_ts + 6.0, posts_count=5
        )
        assert not m3, f"Account 2 media 1 triggered mute: {r3}"
        assert not m4, f"Account 2 media 2 triggered mute: {r4}"
        mock_mute.assert_not_called()


@pytest.mark.asyncio
async def test_create_post_never_reuses_wiped_highest_post_num(isolated_test_db):
    """
    After the highest post (#609907) is deleted/wiped, the next post_num must advance
    using max(MAX(post_num), sqlite_sequence.seq) + 1 = #609908 instead of reusing #609907.
    """
    from common.database import create_post

    db = isolated_test_db
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (609906, 'b', 1, '{}', ?, 0)",
        (time.time(),),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (609907, 'b', 2, '{}', ?, 0)",
        (time.time(),),
    )
    await db.execute("INSERT OR REPLACE INTO sqlite_sequence (name, seq) VALUES ('Posts', 609907)")
    await db.commit()

    # Simulate AUTO-WIPE deleting the highest post #609907
    await db.execute("DELETE FROM Posts WHERE post_num = 609907")
    await db.commit()

    new_post_num = await create_post(
        author_id=0,
        board_id="b",
        content={"type": "voice", "text": "Cyberchad voice"},
        timestamp=time.time(),
    )
    assert new_post_num == 609908, f"Expected monotonic post_num 609908 after wiping 609907, got {new_post_num}"


@pytest.mark.asyncio
async def test_delete_posts_from_pm_api_throttling_and_retry_after_3_retries():
    """
    _delete_message_with_retries allows up to 3 TelegramRetryAfter retries (4 attempts total),
    and _delete_posts_from_pm_api chunks at 20 with 0.85s delay (~23.5 req/s).
    """
    bot = MagicMock()
    attempts = {}

    async def mock_delete_message(uid, mid):
        attempts[uid] = attempts.get(uid, 0) + 1
        # User 1 hits 429 three times, succeeds on 4th attempt
        if uid == 1 and attempts[uid] <= 3:
            raise TelegramRetryAfter(method="deleteMessage", message="Flood", retry_after=1)
        # User 2 hits 429 four times -> exceeds 3 retries -> returns False
        if uid == 2 and attempts[uid] <= 4:
            raise TelegramRetryAfter(method="deleteMessage", message="Flood", retry_after=1)
        return True

    bot.delete_message = AsyncMock(side_effect=mock_delete_message)
    sleep_calls = []

    async def fake_sleep(delay):
        sleep_calls.append(delay)

    # 25 messages -> 2 chunks (20 + 5), 1 inter-chunk sleep of 0.85s
    msgs = [(i, 1000 + i, "b") for i in range(1, 26)]
    with patch("main.GLOBAL_BOTS", {}), \
         patch("asyncio.sleep", side_effect=fake_sleep):
        deleted = await _delete_posts_from_pm_api(msgs, bot)

    assert deleted == 24  # 25 total minus user 2 (exhausted 3 retries)
    assert attempts[1] == 4
    assert attempts[2] == 4
    assert 0.85 in sleep_calls


@pytest.mark.asyncio
async def test_captioned_media_evaluated_by_text_detectors_and_cross_board_wall_mutes_all():
    from common.spam_filter import (
        evaluate_message_for_autoshadowmute,
        is_user_in_memory_shadow_muted,
        clear_in_memory_shadow_mutes,
        _board_recent_wall_of_texts,
    )

    uid_cap = 910777
    uid_wall = 910778
    for u in (uid_cap, uid_wall):
        clear_in_memory_shadow_mutes(u)
    _board_recent_wall_of_texts.clear()

    beggar_caption = (
        "Аноны, немного неловко просить, но сейчас действительно нужна помощь.\n"
        "Остался без работы, продуктов практически нет, купить себе поесть не на что.\n"
        "ТГ: @scam_caption_test"
    )
    with patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.database.apply_shadow_mute", new=AsyncMock(return_value=time.time() + 1800.0)), \
         patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=10)):
        muted, reason, _ = await evaluate_message_for_autoshadowmute(
            user_id=uid_cap,
            board_id="b",
            content={"caption": beggar_caption, "file_id": "AgACAgPhotoCaption123", "file_unique_id": "UniqCap123"},
            msg_type="photo",
            raw_content_type="photo",
            file_unique_id="UniqCap123",
            file_id="AgACAgPhotoCaption123",
            now_ts=time.time(),
            posts_count=10,
        )
        assert muted is True
        assert "попрошай" in reason.lower()

        long_wall = (
            "Это очень длинный рекламный или рейдовый текст для проверки кросс-борд веерного спама "
            "по нескольким доскам подряд в течение пяти минут без перерыва."
        )
    with patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.db_pool.get_pool", new=AsyncMock(side_effect=RuntimeError("no_db"))), \
         patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=10)):
        m1, _, _ = await evaluate_message_for_autoshadowmute(
            user_id=uid_wall, board_id="b", content=long_wall, msg_type="text", raw_content_type="text", now_ts=1797000000.0, posts_count=10
        )
        assert m1 is False
        m2, r2, _ = await evaluate_message_for_autoshadowmute(
            user_id=uid_wall, board_id="po", content=long_wall, msg_type="text", raw_content_type="text", now_ts=1797000030.0, posts_count=10
        )
        assert m2 is True and "Веерный спам" in r2
        # Cross-board wall blast must mute across ALL boards (including /vg/), not only /po/
        assert is_user_in_memory_shadow_muted(uid_wall, "vg") is True

    clear_in_memory_shadow_mutes(uid_cap)
    clear_in_memory_shadow_mutes(uid_wall)
    _board_recent_wall_of_texts.clear()



