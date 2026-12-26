# -*- coding: utf-8 -*-
import pytest
from common.anon_identity import generate_anon_name
from site_tgach.main import (
    _convert_and_enrich_posts,
    nick_from_hash,
    to_makaba_post,
    verify_captcha_solution,
    safe_user_hash,
    _HASH_TO_ANON_NAME,
)


def test_anon_identity_sync_between_bot_and_site():
    """
    Verifies that public site posts hide per-user anon IDs (all human posts render
    as plain anonymous 'Аноним' / 'Anonymous'), while author_id stays safely hashed
    server-side and AI persona posts keep their display name.
    """
    test_uids = [6557599214, 123456789, 987654321, 42, 1000000001]

    for uid in test_uids:
        expected_masked_hash = safe_user_hash(uid)

        raw_post = {
            "post_num": 100 + (uid % 1000),
            "board_id": "b",
            "author_id": uid,
            "content": {"text": f"Test post from {uid}", "type": "text"},
            "timestamp": 1700000000,
        }

        enriched_posts = _convert_and_enrich_posts([raw_post])
        post = enriched_posts[0]

        # 1. Human posts on the site must NOT expose per-user anon IDs
        assert post["anon_name"] == "Аноним"

        # 2. Post author_id must stay safely hashed server-side for is_yours / moderation
        assert post["author_id"] == expected_masked_hash
        assert len(post["author_id"]) == 12

        # 3. Jinja template filter nick_from_hash must return plain anonymous label
        assert nick_from_hash(post["author_id"], stream="ru") == "Аноним"
        assert nick_from_hash(post["author_id"], stream="en") == "Anonymous"

        # 4. Makaba export to_makaba_post must return plain anonymous label
        makaba = to_makaba_post(post, "b")
        assert makaba["name"] == "Аноним"


def test_anon_identity_idempotency():
    """
    Verifies that running _convert_and_enrich_posts multiple times
    is strictly idempotent and keeps human posts anonymous while preserving AI names.
    """
    uid = 6557599214
    post = {
        "post_num": 555,
        "board_id": "b",
        "author_id": uid,
        "content": {"text": "Idempotency check", "type": "text"},
        "timestamp": 1700000000,
    }

    first_pass = _convert_and_enrich_posts([post])[0]
    author_hash_1 = first_pass["author_id"]
    anon_name_1 = first_pass["anon_name"]

    assert anon_name_1 == "Аноним"
    assert author_hash_1 == safe_user_hash(uid)

    second_pass = _convert_and_enrich_posts([first_pass])[0]
    assert second_pass["author_id"] == author_hash_1
    assert second_pass["anon_name"] == "Аноним"

    ai_post = {
        "post_num": 556,
        "board_id": "b",
        "author_id": 0,
        "content": {"type": "voice", "is_ai": True, "is_cyberchad": True, "roast_text": "test"},
        "timestamp": 1700000001,
    }
    enriched_ai = _convert_and_enrich_posts([ai_post])[0]
    assert enriched_ai["anon_name"] == "Киберчед"


def test_verify_captcha_solution_all_modes():
    """
    Verifies captcha verification logic for all supported modes,
    especially 'major' and 'protocol' which previously caused loop lockouts.
    """
    # 1. Major mode (FSB denunciation)
    major_session = {"mode": "major"}
    assert verify_captcha_solution(major_session, "denounced") is True
    assert verify_captcha_solution(major_session, "DENOUNCED") is True
    assert verify_captcha_solution(major_session, "invalid") is False
    assert verify_captcha_solution(major_session, None) is False

    # 2. Protocol mode (interrogation confession or silence)
    protocol_session = {"mode": "protocol"}
    assert verify_captcha_solution(protocol_session, "confessed") is True
    assert verify_captcha_solution(protocol_session, "silent_consent") is True
    assert verify_captcha_solution(protocol_session, "CONFESSED") is True
    assert verify_captcha_solution(protocol_session, "refused") is False
    assert verify_captcha_solution(protocol_session, None) is False

    # 3. Can mode
    can_session = {"mode": "can"}
    assert verify_captcha_solution(can_session, "opened") is True
    assert verify_captcha_solution(can_session, "closed") is False

    # 4. Math mode
    math_session = {"mode": "math", "answer": 42}
    assert verify_captcha_solution(math_session, "42") is True
    assert verify_captcha_solution(math_session, "41") is False

    # 5. Monkey mode
    monkey_session = {"mode": "monkey", "target_x": 100, "target_y": 150}
    assert verify_captcha_solution(monkey_session, None, captcha_x=105, captcha_y=145) is True
    assert verify_captcha_solution(monkey_session, None, captcha_x=130, captcha_y=150) is False

    # 6. Bottle mode
    bottle_session = {"mode": "bottle", "start_angle": 180}
    # final_angle = (180 + 175) % 360 = 355 (> 345) -> valid
    assert verify_captcha_solution(bottle_session, "175") is True
    # final_angle = (180 + 0) = 180 -> invalid
    assert verify_captcha_solution(bottle_session, "0") is False

    # 7. Word mode
    word_session = {"mode": "word", "word": "АБУ"}
    assert verify_captcha_solution(word_session, "АБУ") is True
    assert verify_captcha_solution(word_session, "ЛОХ") is False

    # 8. Escobar / Fan / Spank modes
    for m in ("escobar", "fan", "spank"):
        sess = {"mode": m}
        assert verify_captcha_solution(sess, "success") is True
        assert verify_captcha_solution(sess, "failed") is False


def test_main_js_captcha_lockout_fixes():
    """
    Verifies that site_tgach/static/js/main.js has:
    1. isSolved flag in CaptchaManager.
    2. Unlock verification in moveTo using isSolved.
    3. Conditional CaptchaManager.reset() only on captcha-specific errors (no endless loops).
    """
    with open("site_tgach/static/js/main.js", "r", encoding="utf-8") as f:
        js = f.read()

    assert "isSolved: false" in js, "CaptchaManager missing isSolved state property"
    assert "this.isSolved || container.classList.contains('captcha-hidden')" in js, (
        "CaptchaManager.moveTo must check this.isSolved to prevent re-locking submit button"
    )
    assert "isCaptchaErr = (xhr.status === 400 || xhr.status === 403) && /captcha|капч|cap_|pow/i.test(errorMsg)" in js, (
        "Form submission error handler must only reset captcha when error is captcha-related"
    )


def test_anon_identity_stream_en():
    """
    Verifies that EN stream posts render plain 'Anonymous' without per-user anon IDs.
    """
    uid = 6557599214
    post = {
        "post_num": 777,
        "board_id": "int",
        "author_id": uid,
        "stream": "en",
        "content": {"text": "Hello world", "type": "text"},
        "timestamp": 1700000000,
    }

    enriched = _convert_and_enrich_posts([post])[0]
    assert enriched["anon_name"] == "Anonymous"
    assert nick_from_hash(enriched["author_id"], stream="en") == "Anonymous"
    assert to_makaba_post(enriched, "int")["name"] == "Anonymous"


def test_guest_chat_rejection_code_structure():
    """
    Verifies that api_create_post in site_tgach/main.py checks
    is_guest and post_mode == 'chat_post' before captcha/pow validation.
    """
    with open("site_tgach/main.py", "r", encoding="utf-8") as f:
        src = f.read()

    guest_check_pos = src.find('if is_guest and post_mode == "chat_post":')
    captcha_check_pos = src.find('global_captcha = (await get_system_setting("captcha_enabled")) == "true"')

    assert guest_check_pos != -1, "Guest chat check not found in main.py"
    assert captcha_check_pos != -1, "Captcha check not found in main.py"
    assert guest_check_pos < captcha_check_pos, (
        "Guest chat check must execute BEFORE captcha validation to prevent guest captcha loop trap"
    )

