# -*- coding: utf-8 -*-
"""Wave 30 regression tests: Anti-Dox/PII redaction in spam_filter reasons + audio/voice flood guard."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

import common.spam_filter as sf


@pytest.fixture(autouse=True)
def _reset_wave30_state():
    uids = list(range(930001, 930050))
    for u in uids:
        sf.clear_in_memory_shadow_mutes(u)
        sf.reset_audio_flood_tracker(u)
        sf.reset_media_burst_tracker(u)
        sf._user_request_timestamps.pop(u, None)
        sf._bayan_tracker.pop(u, None)
        for b_map in sf._spam_trackers.values():
            b_map.pop(u, None)
    sf._board_recent_wall_of_texts.clear()
    yield
    for u in uids:
        sf.clear_in_memory_shadow_mutes(u)
        sf.reset_audio_flood_tracker(u)
        sf.reset_media_burst_tracker(u)
        sf._user_request_timestamps.pop(u, None)
        sf._bayan_tracker.pop(u, None)
        for b_map in sf._spam_trackers.values():
            b_map.pop(u, None)
    sf._board_recent_wall_of_texts.clear()


@pytest.mark.parametrize(
    "raw_phone,expected_prefix,expected_tail",
    [
        ("+380501234331", "+380****", "331"),
        ("+79991234567", "+7****", "567"),
        ("+7 (916) 555-12-34", "+7****", "234"),
        ("89031112233", "8****", "233"),
        ("+77011234567", "+7****", "567"),
        ("+375291234567", "+375****", "567"),
    ],
)
def test_check_link_or_ad_spam_masks_phone_in_reason(raw_phone, expected_prefix, expected_tail):
    is_spam, reason = sf.check_link_or_ad_spam(930001, "b", f"слив номера {raw_phone} звоните", posts_count=100)
    assert is_spam is True
    assert "Anti-Dox" in reason
    assert raw_phone not in reason
    digits_only = "".join(ch for ch in raw_phone if ch.isdigit())
    assert digits_only not in reason
    assert digits_only[-8:] not in reason
    assert expected_prefix in reason
    assert reason.endswith(expected_tail)


def test_check_phone_dox_and_log_never_leak_raw_phone(caplog):
    raw_phone = "+380671112331"
    with caplog.at_level(logging.WARNING, logger="spam_filter"):
        is_dox, masked_text, reason = sf.check_phone_dox(930002, "b", f"деанон {raw_phone}")
    assert is_dox is True
    assert raw_phone not in masked_text
    assert "Anti-Dox" in reason
    assert raw_phone not in reason
    assert "380671112331" not in reason
    assert "+380****331" in reason
    assert caplog.records
    for rec in caplog.records:
        msg = rec.getMessage()
        assert raw_phone not in msg
        assert "380671112331" not in msg
        assert "+380****331" in msg


def test_zero_width_obfuscated_phone_masked_in_reason():
    obf = "+380\u200b501234\u200d331"
    is_spam, reason = sf.check_link_or_ad_spam(930003, "b", f"тел {obf}", posts_count=5)
    assert is_spam is True
    assert "Anti-Dox" in reason
    assert "380501234331" not in reason
    assert "501234331" not in reason
    assert "+380****331" in reason


def test_sybil_raid_reason_masks_prev_user_id():
    wall = (
        "Это длинное тестовое сообщение для проверки маскирования идентификатора автора "
        "в причине срабатывания детектора скоординированного рейда на доске без утечек PII."
    )
    t0 = 1800000000.0
    prev_uid = 8549316994
    attacker_uid = 930004
    res1, _, _ = sf.check_sybil_and_wall_of_text_raid(prev_uid, "b", wall, now_ts=t0)
    assert res1 is False
    res2, reason2, mute2 = sf.check_sybil_and_wall_of_text_raid(attacker_uid, "b", wall, now_ts=t0 + 10.0)
    assert res2 is True
    assert mute2 == 86400
    assert "Sybil Raid" in reason2
    assert str(prev_uid) not in reason2
    assert "***994" in reason2


def test_redact_reason_pii_covers_all_categories_and_preserves_normal_reasons():
    samples = [
        ("email alice.smith@example.com", "a***@example.com", "alice.smith@example.com"),
        ("email a@b.com", "a***@b.com", "a@b.com"),
        ("карта 2202 2000 1234 5678", "****5678", "2202 2000 1234 5678"),
        ("паспорт серия 4512 номер 345678", "[ПАСПОРТ СКРЫТ]", "345678"),
        ("паспорт 45 12 654321", "[ПАСПОРТ СКРЫТ]", "654321"),
        ("IP 192.168.10.42", "[IP скрыт]", "192.168.10.42"),
        ("IPv6 2001:db8::1", "[IP скрыт]", "2001:db8::1"),
        ("ФИО Иванов Иван Иванович", "И*** И. И.", "Иванов Иван Иванович"),
        ("токен 1234567890:AAHbcdefghijklmnopqrstuvwxyz123456", "<telegram-token-redacted>", "AAHbcdefghijklmnopqrstuvwxyz123456"),
        ("ключ AIzaSyD1234567890123456789012345", "<api-token-redacted>", "AIzaSyD1234567890123456789012345"),
        ("ключ gsk_abcdefghijklmnopqrstuvwxyz1234", "<api-token-redacted>", "gsk_abcdefghijklmnopqrstuvwxyz1234"),
        ("от пользователя 8549316994", "***994", "8549316994"),
        ("международный +44 20 7946 0958", "+44****958", "7946 0958"),
    ]
    for raw, expected, forbidden in samples:
        out = sf.redact_reason_pii(raw)
        assert expected in out, f"{raw!r} -> {out!r} missing {expected!r}"
        assert forbidden not in out, f"{raw!r} -> {out!r} leaked {forbidden!r}"
        # Idempotency
        assert sf.redact_reason_pii(out) == out

    safe_reasons = [
        "Повторный спам длинной пастой (3+ за 15 мин)",
        "Burst флуд: 9 сообщений за 4.0с",
        "Аудио-флуд: 5 аудио/голосовых за 10.0с",
        "Повтор сообщения/медиа (fingerprint: text:0123456789abcdef)",
        "Веерный спам длинной пастой по доскам (/b/ -> /po/)",
        "Запрещенная инвайт-ссылка Telegram",
        "Пост #644166",
    ]
    for safe in safe_reasons:
        assert sf.redact_reason_pii(safe) == safe


@pytest.mark.asyncio
async def test_apply_shadow_mute_sanitizes_reason_before_db():
    uid = 930005
    mock_orig = AsyncMock(return_value=1900000000.0)
    with patch.object(sf, "_orig_db_apply_shadow_mute", mock_orig), \
         patch("common.database.get_shadow_mute_info", new=AsyncMock(return_value={"is_muted": False})):
        await sf.apply_shadow_mute(
            uid,
            "b",
            duration_seconds=300.0,
            reason="Anti-Dox +380501234331 email bob@test.ru user=8549316994",
        )
    mock_orig.assert_awaited_once()
    passed_reason = mock_orig.call_args.kwargs["reason"]
    assert "380501234331" not in passed_reason
    assert "+380****331" in passed_reason
    assert "bob@test.ru" not in passed_reason
    assert "b***@test.ru" in passed_reason
    assert "8549316994" not in passed_reason
    assert "***994" in passed_reason


@pytest.mark.asyncio
async def test_ancient_user_31_audio_flood_in_half_second_blocked():
    """Reproduces prod incident #644166-#644196 (ancient user, 31 separate audio posts in 0.518s)."""
    uid = 930010
    base_ts = 1798889177.043
    blocked_at = None
    blocked_count = 0
    mute_calls = []

    async def fake_apply_mute(user_id, board_id, duration_seconds=1200.0, reason="", is_exponential=False):
        mute_calls.append((user_id, board_id, duration_seconds, reason))
        exp = base_ts + duration_seconds
        sf.set_in_memory_shadow_mute(user_id, board_id, exp)
        return exp

    with patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.database.apply_shadow_mute", side_effect=fake_apply_mute):
        for i in range(31):
            ts = base_ts + (0.518 * i / 30.0)
            fid = f"CQACAgIAAxkBElL_track_{i:02d}_unique_audio"
            should_mute, reason, _ = await sf.evaluate_message_for_autoshadowmute(
                user_id=uid,
                board_id="b",
                content=fid,
                msg_type="audio",
                raw_content_type="audio",
                file_unique_id=f"AgAD_aud_{i:02d}",
                file_id=fid,
                now_ts=ts,
                posts_count=12685,  # ancient tier (2.0x multiplier)
                media_group_id=None,
            )
            if should_mute:
                blocked_count += 1
                if blocked_at is None:
                    blocked_at = (i + 1, reason)

    assert blocked_at is not None, "31-track audio flood was NOT blocked!"
    assert blocked_at[0] == sf.AUDIO_BURST_LIMIT + 1  # 5th track triggers mute
    assert "Аудио-флуд" in blocked_at[1]
    assert blocked_count == 31 - sf.AUDIO_BURST_LIMIT
    assert len(mute_calls) == 1
    assert mute_calls[0][2] >= sf.FLOOD_BASE_MUTE_SEC


def test_legit_audio_drops_and_albums_allowed_and_voice_minute_limit_enforced():
    # 1. Real 3-track drop in 0.104s (like author 1890028643 #632378..#632380) must pass
    uid_legit = 930011
    t0 = 1798800000.0
    for i in range(3):
        is_fl, reason = sf.check_flood(
            uid_legit, "b", now_ts=t0 + i * 0.05, posts_count=0, is_media=True, media_type="audio"
        )
        assert is_fl is False, f"Legit track {i+1}/3 falsely blocked: {reason}"

    # 2. Voice flood (>8 in 60s spaced >10s apart? Wait: max 8 in 60s -> test 3 per 12s -> 9th blocked)
    uid_voice = 930012
    ts_list = [t0, t0 + 1, t0 + 2, t0 + 15, t0 + 16, t0 + 17, t0 + 30, t0 + 31]
    for idx, ts in enumerate(ts_list):
        is_fl, reason = sf.check_flood(
            uid_voice, "b", now_ts=ts, posts_count=12685, is_media=True, media_type="voice"
        )
        assert is_fl is False, f"Voice {idx+1}/8 falsely blocked: {reason}"
    is_fl_9, reason_9 = sf.check_flood(
        uid_voice, "b", now_ts=t0 + 32, posts_count=12685, is_media=True, media_type="voice"
    )
    assert is_fl_9 is True
    assert "Аудио-флуд" in reason_9

    # 3. Audio album (media_group_id set, 10 tracks) must NOT be blocked
    uid_album = 930013
    for i in range(10):
        is_fl, reason = sf.check_flood(
            uid_album,
            "b",
            now_ts=t0 + i * 0.02,
            posts_count=5,
            is_media=True,
            media_group_id="audio_album_999",
            media_type="audio",
        )
        assert is_fl is False, f"Album audio track {i+1}/10 falsely blocked: {reason}"


@pytest.mark.asyncio
async def test_legacy_analyze_message_for_spam_no_longer_bypasses_audio():
    uid = 930014
    hit_ban = False
    for i in range(12):
        res, _ = await sf.analyze_message_for_spam(
            uid, "b", f"track_{i}", "audio", "audio", skip_bayan=True, posts_count=5
        )
        if res == sf.SpamResult.BAN_REQUIRED:
            hit_ban = True
            break
    assert hit_ban is True


def test_prune_stale_audio_timestamps_and_sr375_slang_pls():
    uid = 930015
    t0 = 1798800000.0
    sf.check_flood(uid, "b", now_ts=t0, posts_count=0, is_media=True, media_type="audio")
    assert uid in sf._user_audio_timestamps
    pruned = sf.prune_stale_spam_filter_state(now_ts=t0 + sf.AUDIO_MINUTE_WINDOW + 1.0)
    assert pruned["_user_audio_timestamps"] >= 1
    assert uid not in sf._user_audio_timestamps

    # SR#375 regression: 'плс' must not falsely trigger keysmash for newbies (<100 posts)
    assert sf.is_actual_keysmash_or_gibberish("уххх какая альтушечка, мяукни в кружочке плс", posts_count=0) is False
    assert sf.is_actual_keysmash_or_gibberish("asdfgh", posts_count=0) is True
