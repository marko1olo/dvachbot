# -*- coding: utf-8 -*-
"""
tests/test_wardrobe_ux_cards.py — Comprehensive tests for Wardrobe UX,
Expired/Broken Slot Visibility, Toxicity Tactical Effects, Cyber-Ushanka
Laxative Immunity, Set Progress, and Stats Profile Card Rendering.
"""

import io
import json
import time
from unittest.mock import MagicMock, patch

from PIL import Image

import stats_generator
from common.html_utils import balance_html_tags
from wardrobe_engine import (
    CLOTHING_CATALOG,
    SET_BONUSES,
    _format_duration_ago,
    add_item_duration,
    apply_armor_durability_hit,
    calculate_item_repair_cost,
    degrade_equipped_gear_on_combat,
    equip_item,
    format_active_set_bonuses_summary,
    format_dressing_room_text,
    format_durability_bar,
    format_equipment_slot_line,
    format_inventory_equipped_block,
    format_inventory_wardrobe_section,
    format_toxicity_combat_effect,
    format_wardrobe_full_card,
    format_wardrobe_stats_summary,
    format_wardrobe_status,
    get_active_set_bonuses,
    get_equipped_gear,
    get_expired_equipped_gear,
    get_owned_wardrobe_items,
    get_wardrobe_durability_warnings,
    get_wardrobe_set_progress,
    get_wardrobe_total_stats,
    repair_wardrobe_item,
    sanitize_anon_display,
)


def test_expired_equipped_slots_surfaced_without_breaking_active_gear():
    now = 1_760_000_000
    active_items = {
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": now - 7200,
        "equipped_torso": "body_cloak",
        "body_cloak_expires": now + 3600,
        "body_cloak_durability": 0.0,
        "body_cloak_broken": True,
        "equipped_feet": "feet_boots",  # missing _expires -> inactive & surfaced as expired
    }

    eq = get_equipped_gear(active_items, current_time=now)
    assert eq["head"] is None
    assert eq["feet"] is None
    assert eq["torso"] is not None and eq["torso"]["is_broken"] is True

    exp = get_expired_equipped_gear(active_items, current_time=now)
    assert set(exp.keys()) == {"head", "feet"}
    assert exp["head"]["id"] == "hat_helmet"
    assert exp["head"]["missing_ttl"] is False
    assert "⌛ ПРОСРОЧЕНО" in exp["head"]["expired_label"]
    assert "2ч" in exp["head"]["expired_label"]
    assert exp["feet"]["missing_ttl"] is True
    assert "⏳ НЕТ TTL" in exp["feet"]["expired_label"]

    head_line = format_equipment_slot_line("head", None, active_items, current_time=now)
    assert "⌛ ПРОСРОЧЕНО" in head_line
    assert "/unequip head" in head_line

    feet_line = format_equipment_slot_line("feet", None, active_items, current_time=now)
    assert "⏳ НЕТ TTL" in feet_line
    assert "/unequip feet" in feet_line

    torso_line = format_equipment_slot_line("torso", eq["torso"], active_items, current_time=now)
    assert "💔 СЛОМАНО -> <code>/repair body_cloak</code>" in torso_line

    warnings = get_wardrobe_durability_warnings(active_items, current_time=now)
    assert any("ПРОСРОЧЕН" in w and "Шлем ОМОНа" in w for w in warnings)
    assert any("нет TTL" in w and "Берцы ОМОНа" in w for w in warnings)
    assert any("СЛОМАН" in w and "/repair body_cloak" in w for w in warnings)

    status_text = format_wardrobe_status(active_items, current_time=now)
    assert "⌛ ПРОСРОЧЕНО" in status_text
    assert "⏳ НЕТ TTL" in status_text
    assert "💔 СЛОМАНО" in status_text

    inv_sec = format_inventory_wardrobe_section(active_items, current_time=now)
    assert "⌛ ПРОСРОЧЕНО" in inv_sec
    assert "⏳ НЕТ TTL" in inv_sec
    assert "/unequip" in inv_sec

    inv_block = format_inventory_equipped_block(active_items, current_time=now)
    assert "⌛ ПРОСРОЧЕНО" in inv_block
    assert "⏳ НЕТ TTL" in inv_block
    assert "💔 СЛОМАНО -> <code>/repair body_cloak</code>" in inv_block


def test_tinfoil_alias_expiry_and_nan_expires_resilience():
    now = 1_760_000_000

    # 1. Shop/lootbox hat_tinfoil stores tinfoil_hat / tinfoil_until without hat_tinfoil_expires
    tinfoil_active = {
        "equipped_head": "hat_tinfoil",
        "owned_hat_tinfoil": True,
        "tinfoil_hat": now + 3600,
        "tinfoil_until": now + 3600,
    }
    stats = get_wardrobe_total_stats(tinfoil_active, current_time=now)
    assert stats["total_defense"] == 35
    assert get_equipped_gear(tinfoil_active, current_time=now)["head"]["id"] == "hat_tinfoil"
    assert get_expired_equipped_gear(tinfoil_active, current_time=now) == {}
    assert len(get_owned_wardrobe_items(tinfoil_active, current_time=now)) == 1

    # 2. Explicit hat_tinfoil_expires=0 overrides even if tinfoil_hat existed, or expired tinfoil_hat
    tinfoil_expired = {
        "equipped_head": "hat_tinfoil",
        "tinfoil_hat": now - 10,
        "tinfoil_until": now - 10,
    }
    assert get_wardrobe_total_stats(tinfoil_expired, current_time=now)["total_defense"] == 0
    assert "head" in get_expired_equipped_gear(tinfoil_expired, current_time=now)

    # 3. Missing _expires / ts=0 / hat_crown without TTL must remain inactive (Wave 6)
    #    and be labeled as missing TTL rather than "expired 56 years ago"
    missing_exp = {"equipped_head": "hat_crown", "owned_hat_crown": True}
    assert get_equipped_gear(missing_exp, current_time=now)["head"] is None
    assert get_wardrobe_total_stats(missing_exp, current_time=now)["total_defense"] == 0
    exp_crown = get_expired_equipped_gear(missing_exp, current_time=now)["head"]
    assert exp_crown["missing_ttl"] is True
    assert exp_crown["is_expired"] is False
    assert exp_crown["expired_ago_sec"] == 0
    assert "⏳ НЕТ TTL" in exp_crown["expired_label"]
    assert "20000" not in exp_crown["expired_label"] and "д " not in exp_crown["expired_label"]

    # Synthetic tiny epoch ts=1 must not emit "20370д назад"
    epoch_one = {"equipped_head": "hat_helmet", "hat_helmet_expires": 1}
    exp_epoch = get_expired_equipped_gear(epoch_one, current_time=now)["head"]
    assert exp_epoch["missing_ttl"] is False
    assert exp_epoch["expired_label"] == "⌛ ПРОСРОЧЕНО"
    assert _format_duration_ago(0) == "меньше минуты"
    assert _format_duration_ago(now - 1) == "давно"

    # 4. Non-numeric / None / NaN _expires must never raise TypeError
    corrupted_exp = {
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": None,
        "equipped_torso": "body_cloak",
        "body_cloak_expires": float("nan"),
        "equipped_feet": "feet_boots",
        "feet_boots_expires": "bad_value",
    }
    safe_stats = get_wardrobe_total_stats(corrupted_exp, current_time=now)
    assert safe_stats["total_defense"] == 0
    exp_corrupted = get_expired_equipped_gear(corrupted_exp, current_time=now)
    assert len(exp_corrupted) == 3
    assert all(v["missing_ttl"] is True for v in exp_corrupted.values())

    # equip_item with corrupted/missing _expires must not crash
    ok_corrupt, msg_corrupt = equip_item(
        {"owned_hat_helmet": True, "hat_helmet_expires": None},
        "hat_helmet",
    )
    assert ok_corrupt is False
    assert "истек" in msg_corrupt


def test_toxicity_combat_effect_and_cyber_ushanka_immunity():
    now = 1_760_000_000
    assert "мирный вайб" in format_toxicity_combat_effect(-10)
    assert "0%" in format_toxicity_combat_effect(0, compact=True)

    # Capped at toxicity >= 200 -> -20% rob deflect, -25% mute resist, +30% duration
    capped = format_toxicity_combat_effect(250, compact=False)
    assert "-20%" in capped
    assert "-25%" in capped
    assert "+30%" in capped

    active_items = {
        "equipped_head": "hat_cyber_ushanka",
        "hat_cyber_ushanka_is_permanent": True,
        "equipped_torso": "body_straitjacket",
        "body_straitjacket_expires": now + 3600,
    }
    # 15 + 40 = 55 toxicity
    summary = format_wardrobe_stats_summary(active_items, current_time=now)
    assert "+55" in summary
    assert "пробив брони -11%" in summary
    assert "пробив мут-резиста -13%" in summary
    assert "+16.5% к длительности атак" in summary
    assert "Кибер-Ушанка" in summary
    assert "/curse" in summary

    slot_line = format_equipment_slot_line("head", get_equipped_gear(active_items, current_time=now)["head"])
    assert "🚽 иммун /curse" in slot_line

    inv_block = format_inventory_equipped_block(active_items, current_time=now)
    assert "☣️ +55" in inv_block
    assert "пробив -11% / -13% резиста, +16.5% атак" in inv_block
    assert "🚽 /curse (Ушанка)" in inv_block


def test_partial_set_progress_and_neo_variants():
    now = 1_760_000_000

    # 1/2 Riot Police with expired boots -> hint says prolong boots
    riot_partial = {
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": now + 3600,
        "equipped_feet": "feet_boots",
        "feet_boots_expires": now - 100,
    }
    progress = get_wardrobe_set_progress(riot_partial, current_time=now)
    assert len(progress) == 1
    assert progress[0]["id"] == "set_riot_police"
    assert progress[0]["have"] == 1
    assert progress[0]["total"] == 2
    assert "продли" in progress[0]["hint"]

    summary = format_active_set_bonuses_summary(riot_partial, current_time=now)
    assert "1/2 вещей до сета" in summary
    assert "Силовик ОМОНа" in summary

    # 1/2 Neo with owned thug glasses -> hint recommends equip
    neo_partial = {
        "equipped_torso": "body_cloak",
        "body_cloak_expires": now + 3600,
        "owned_face_thug_glasses": True,
        "face_thug_glasses_expires": now + 3600,
    }
    neo_prog = get_wardrobe_set_progress(neo_partial, current_time=now)
    assert len(neo_prog) == 1
    assert neo_prog[0]["id"] == "set_neo"
    assert "надень" in neo_prog[0]["hint"]

    # Completed set should NOT appear in progress
    riot_full = {
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": now + 3600,
        "equipped_feet": "feet_boots",
        "feet_boots_expires": now + 3600,
    }
    assert len(get_active_set_bonuses(riot_full, current_time=now)) == 1
    assert get_wardrobe_set_progress(riot_full, current_time=now) == []


def test_dressing_room_and_full_card_limits_privacy_and_html():
    now = 1_760_000_000
    secret_uid = 987654321
    active_items = {
        "equipped_head": "hat_cyber_ushanka",
        "hat_cyber_ushanka_is_permanent": True,
        "equipped_torso": "body_cloak",
        "body_cloak_expires": now + 3600,
        "body_cloak_durability": 0.0,
        "body_cloak_broken": True,
        "equipped_face": "face_anon_mask",
        "face_anon_mask_expires": now - 600,
        "equipped_feet": "feet_boots",
        "feet_boots_expires": now + 3600,
    }
    for cid in list(CLOTHING_CATALOG.keys())[:10]:
        active_items[f"owned_{cid}"] = True
        active_items[f"{cid}_expires"] = now + 7200

    dr_text = format_dressing_room_text(
        user_id=secret_uid,
        balance=float("nan"),
        active_items=active_items,
        page=1,
        page_size=6,
        current_time=now,
    )
    assert len(dr_text) <= 850
    assert str(secret_uid) not in dr_text
    assert "⌛ ПРОСРОЧЕНО" in dr_text
    assert "💔" in dr_text
    assert "/repair body_cloak" in dr_text
    assert "1/2 вещей до сета" in dr_text
    assert "☣️ +30" in dr_text
    assert "/curse" in dr_text
    assert balance_html_tags(dr_text) == dr_text

    full_card = format_wardrobe_full_card(
        active_items=active_items,
        user_id=secret_uid,
        balance=15000.0,
        current_time=now,
    )
    assert str(secret_uid) not in full_card
    assert "ПРОСРОЧЕНО" in full_card
    assert "СЛОМАНО" in full_card
    assert "1/2 вещей до сета" in full_card
    assert "Кибер-Ушанка" in full_card


def test_stats_generator_text_report_and_png_badges():
    now = int(time.time())
    active_items = {
        "equipped_head": "hat_cyber_ushanka",
        "hat_cyber_ushanka_is_permanent": True,
        "equipped_torso": "body_tracksuit",
        "body_tracksuit_expires": now + 3600,
        "body_tracksuit_durability": 0.0,
        "body_tracksuit_broken": True,
        "equipped_feet": "feet_slippers",
        "feet_slippers_expires": now - 180,
        "equipped_face": "face_wasserman_glasses",
        "face_wasserman_glasses_expires": now + 3600,
    }

    card_data = stats_generator.UserStatsCardData(
        user_id=555666777,
        board_id="b",
        schizo_name="ПрофильАнона",
        role_name="Анон",
        posts_count=150,
        balance=5000.0,
        active_items=active_items,
    )
    report = stats_generator._format_text_report(card_data)
    assert len(report) <= 1024
    assert "555666777" not in report
    assert "⌛ ПРОСРОЧЕНО" in report
    assert "💔 СЛОМАНО -> /repair body_tracksuit" in report
    assert "1/2 вещей до сета" in report
    assert "пробив -3% / -3% резиста, +4.5% атак" in report
    assert "иммун /curse (Кибер-Ушанка)" in report
    assert balance_html_tags(report) == report

    # PNG card renders without error and populates gear_* stats automatically
    png_buf = stats_generator.draw_user_stats_card(card_data)
    assert isinstance(png_buf, io.BytesIO)
    png_buf.seek(0)
    img = Image.open(png_buf)
    assert img.size == (960, 540)
    assert card_data.gear_defense == 40  # hat_cyber_ushanka (30) + face_wasserman_glasses (10)
    assert card_data.gear_toxicity == 15

    # Mock non-numeric gear fields must not suppress wardrobe section
    mock_data = MagicMock()
    mock_data.user_id = 123
    mock_data.board_id = "b"
    mock_data.schizo_name = "MockAnon"
    mock_data.role_name = "Анон"
    mock_data.custom_prefix = ""
    mock_data.posts_count = 10
    mock_data.rx_received = 1
    mock_data.rx_given = 1
    mock_data.approval_pct = 100
    mock_data.balance = 100.0
    mock_data.mutes_count = 0
    mock_data.cringe_factor = 0
    mock_data.chronotype = "Сыч"
    mock_data.slang_comment = "Ок"
    mock_data.duel_wins = 0
    mock_data.duel_losses = 0
    mock_data.active_items = {
        "equipped_head": "hat_cyber_ushanka",
        "hat_cyber_ushanka_is_permanent": True,
    }
    mock_report = stats_generator._format_text_report(mock_data)
    assert "Кибер-Ушанка" in mock_report
    assert "иммун /curse (Кибер-Ушанка)" in mock_report


def test_fetch_user_stats_data_ignores_expired_badges():
    now = int(time.time())
    expired_items = {
        "equipped_head": "hat_crown",
        "hat_crown_expires": now - 600,
        "equipped_face": "face_monocle",
        "face_monocle_expires": now - 600,
    }

    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    mock_cursor.fetchone.side_effect = [
        (100.0, "user", now - 1000, "", json.dumps(expired_items), 0),
        (0,),
        (0, 0),
    ]
    mock_cursor.fetchall.side_effect = [[], [], [(42, 5)]]

    with patch("stats_generator.connect_stats_db", return_value=mock_conn):
        res = stats_generator.fetch_user_stats_data(user_id=42, board_id="b")

    assert res["gear_defense"] == 0
    assert res["gear_toxicity"] == 0
    assert "Олигарх" not in res["badges"]
    assert "Легенда" not in res["badges"]


def test_worst_case_full_luxury_broken_expired_limits_and_png_fit():
    """Verify full-set 5-6 items with longest names + broken/expired never clip mid-tag or overflow PNG."""
    now = int(time.time())
    items = {
        "equipped_head": "hat_cyber_ushanka",
        "hat_cyber_ushanka_is_permanent": True,
        "equipped_torso": "body_cyber_suit",
        "body_cyber_suit_expires": now + 3600,
        "equipped_face": "face_cyber_visor",
        "face_cyber_visor_expires": now + 3600,
        "equipped_feet": "feet_golden_sneakers",
        "feet_golden_sneakers_expires": now - 3600,
    }
    for cid in (
        "hat_golden_crown",
        "body_sheikh_mantle",
        "body_cyber_suit",
        "face_cyber_visor",
        "feet_golden_sneakers",
        "body_dva_ch_mantle",
    ):
        items[f"owned_{cid}"] = True
        if cid != "feet_golden_sneakers":
            items[f"{cid}_expires"] = now + 999 * 3600
        if cid in ("hat_golden_crown", "body_sheikh_mantle", "body_dva_ch_mantle"):
            items[f"{cid}_durability"] = 0.0
            items[f"{cid}_broken"] = True

    dr = format_dressing_room_text(
        user_id=999999999,
        balance=999999999,
        active_items=items,
        page=1,
        page_size=6,
        current_time=now,
    )
    assert len(dr) <= 850
    assert balance_html_tags(dr) == dr
    assert "⌛ ПРОСРОЧЕНО" in dr
    assert "Кибер-Синдикат" in dr
    assert "/avatar" not in dr  # sanity check it is dressing room text

    # Break body_cyber_suit too -> triggers broken + expired + partial set + 6 long items
    items["body_cyber_suit_durability"] = 0.0
    items["body_cyber_suit_broken"] = True
    dr_broken = format_dressing_room_text(
        user_id=999999999,
        balance=999999999,
        active_items=items,
        page=1,
        page_size=6,
        current_time=now,
    )
    assert len(dr_broken) <= 850
    assert balance_html_tags(dr_broken) == dr_broken
    assert "/repair body_cyber_suit" in dr_broken
    assert "⌛ ПРОСРОЧЕНО" in dr_broken

    # Restore body_cyber_suit for full-set profile report check
    items["body_cyber_suit_durability"] = 100.0
    items["body_cyber_suit_broken"] = False

    badges = ["Чист перед законом", "Сыч-ветеран", "Рецидивист", "Под щитом"]
    cd = stats_generator.UserStatsCardData(
        user_id=999999999,
        board_id="b",
        schizo_name="Супер Длинный Никнейм Анонимуса Борды и Всея Руси",
        custom_prefix="Король Всей Помойки и Император /b/",
        role="admin",
        role_name="Админ",
        posts_count=123456,
        rx_received=99999,
        rx_given=54321,
        balance=987654321,
        cringe_factor=88,
        rank=1,
        total_users=99999,
        chronotype="Дневной щитпостер (15:00)",
        post_style="Лаконичный щитпост",
        avg_len=120,
        badges=badges,
        active_items=items,
        duel_wins=50,
        duel_losses=10,
        slang_comment="ОП-хуй и бог тредов! База сертифицирована, сычи падают ниц.",
    )
    rep = stats_generator._format_text_report(cd)
    assert len(rep) <= 1024
    assert balance_html_tags(rep) == rep
    assert "🛸 🛸" not in rep
    assert "Сет «Кибер-Синдикат»" in rep
    assert "Характеристики шмота:" in rep
    assert "/avatar" in rep

    # PNG card renders cleanly with long title/chronotype/badges + expired status pill
    orig_badges = list(badges)
    png_buf = stats_generator.draw_user_stats_card(cd)
    assert badges == orig_badges
    png_buf.seek(0)
    img = Image.open(png_buf)
    assert img.size == (960, 540)


def test_combat_combinations_with_wardrobe_and_tinfoil_rebuy():
    """Verify Ward 6, hat_cyber_ushanka, hat_helmet, and feet_boots combat interactions."""
    from combat_moderation_engine import calculate_combat_duration_and_backfire, reset_combat_moderation_state

    reset_combat_moderation_state()
    now = int(time.time())

    # 1. Ward 6 with hat_tinfoil renewed via pharma (tinfoil_hat > now) even if hat_tinfoil_expires == 0
    ward6_rebuy = {
        "equipped_torso": "body_straitjacket",
        "body_straitjacket_expires": now + 3600,
        "equipped_head": "hat_tinfoil",
        "hat_tinfoil_expires": 0,
        "tinfoil_hat": now + 7200,
        "tinfoil_until": now + 7200,
    }
    st_w6 = get_wardrobe_total_stats(ward6_rebuy, current_time=now)
    assert st_w6["laxative_immunity"] is True
    assert st_w6["schizo_immunity"] is True
    with patch("random.random", return_value=0.99):
        dur_w6, _, _ = calculate_combat_duration_and_backfire(
            901, 902, "curse", target_posts=300, target_items=ward6_rebuy
        )
    assert dur_w6 == 0

    # 2. hat_cyber_ushanka grants laxative_immunity -> blocks /curse; broken ushanka does NOT
    ushanka_ok = {
        "equipped_head": "hat_cyber_ushanka",
        "hat_cyber_ushanka_is_permanent": True,
    }
    assert get_wardrobe_total_stats(ushanka_ok, current_time=now)["laxative_immunity"] is True
    with patch("random.random", return_value=0.99):
        dur_u, _, _ = calculate_combat_duration_and_backfire(
            903, 904, "curse", target_posts=300, target_items=ushanka_ok
        )
    assert dur_u == 0

    ushanka_broken = dict(ushanka_ok, hat_cyber_ushanka_broken=True, hat_cyber_ushanka_durability=0.0)
    assert get_wardrobe_total_stats(ushanka_broken, current_time=now)["laxative_immunity"] is False
    with patch("random.random", return_value=0.99):
        dur_ub, _, _ = calculate_combat_duration_and_backfire(
            905, 906, "curse", target_posts=300, target_items=ushanka_broken
        )
    assert dur_ub > 0

    # 3. hat_helmet (-50% mute) & feet_boots (shit_immunity) require valid _expires
    helmet_ok = {"equipped_head": "hat_helmet", "hat_helmet_expires": now + 3600}
    boots_ok = {"equipped_feet": "feet_boots", "feet_boots_expires": now + 3600}
    with patch("random.random", return_value=0.99):
        dur_h, _, _ = calculate_combat_duration_and_backfire(
            907, 908, "shoot", target_posts=300, target_items=helmet_ok
        )
        dur_b, _, _ = calculate_combat_duration_and_backfire(
            909, 910, "shit", target_posts=300, target_items=boots_ok
        )
    assert dur_h == 450
    assert dur_b == 0


def test_add_item_duration_resets_broken_state_on_repurchase_or_drop():
    """Re-acquiring an item via shop/lootbox must clear _broken and restore durability=100.0."""
    now = int(time.time())
    items = {
        "owned_hat_helmet": True,
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": now + 100,
        "hat_helmet_durability": 0.0,
        "hat_helmet_broken": True,
        "hat_helmet_unequipped_reason": "сломался из-за 0% прочности",
        "hat_helmet": {"durability": 0.0, "broken": True},
    }
    assert get_wardrobe_total_stats(items, current_time=now)["total_defense"] == 0

    add_item_duration(items, "hat_helmet", 720, is_permanent=False)
    assert items["hat_helmet_broken"] is False
    assert items["hat_helmet_durability"] == 100.0
    assert items["hat_helmet"]["broken"] is False
    assert items["hat_helmet"]["durability"] == 100.0
    assert "hat_helmet_unequipped_reason" not in items
    assert get_wardrobe_total_stats(items, current_time=now)["total_defense"] == 45

    # Even if permanent item was previously broken, re-awarding clears _broken without dropping permanence
    perm_items = {
        "owned_hat_cyber_ushanka": True,
        "equipped_head": "hat_cyber_ushanka",
        "hat_cyber_ushanka_is_permanent": True,
        "hat_cyber_ushanka_durability": 0.0,
        "hat_cyber_ushanka_broken": True,
    }
    add_item_duration(perm_items, "hat_cyber_ushanka", 24, is_permanent=False)
    assert perm_items["hat_cyber_ushanka_is_permanent"] is True
    assert perm_items["hat_cyber_ushanka_broken"] is False
    assert perm_items["hat_cyber_ushanka_durability"] == 100.0
    assert get_wardrobe_total_stats(perm_items, current_time=now)["laxative_immunity"] is True


def test_corrupted_types_nan_multiline_and_negative_balance_resilience():
    """Stress test NaN/inf/bool/list/None/multiline-HTML/negative-balance inputs."""
    now = int(time.time())

    # 1. Wardrobe durability / repair / formatting resilience
    assert "100.0%" in format_durability_bar(float("nan"))
    assert "СЛОМАНО" in format_durability_bar(None, is_broken=True)
    assert "100.0%" in format_durability_bar(True, bar_len=0)
    assert calculate_item_repair_cost("hat_helmet", float("nan"), user_balance=float("nan")) == 0
    assert calculate_item_repair_cost("hat_helmet", 50.0, user_balance=-5000.0) > 0

    broken_nan_inv = {
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": now + 3600,
        "hat_helmet_durability": float("nan"),
        "hat_helmet_broken": "false",  # string "false" must NOT behave as True
        "hat_helmet_is_permanent": "false",
    }
    st = get_wardrobe_total_stats(broken_nan_inv, current_time=now)
    assert st["total_defense"] == 45

    ok_hit, _ = apply_armor_durability_hit(broken_nan_inv, "head", damage_pct=True)
    assert ok_hit is True
    assert broken_nan_inv["hat_helmet_durability"] == 100.0

    # Degrade with corrupted old_dur does not crash
    broken_nan_inv["hat_helmet_durability"] = "corrupt"
    applied, _ = degrade_equipped_gear_on_combat(broken_nan_inv, action="shoot", damage_pct=0.10)
    assert applied is True
    assert broken_nan_inv["hat_helmet_durability"] == 90.0

    # Repair with negative balance & corrupted balance string
    broken_nan_inv["hat_helmet_durability"] = 40.0
    ok_rep, _, rep_cost = repair_wardrobe_item(broken_nan_inv, "hat_helmet", user_balance=-100.0)
    assert ok_rep is True and rep_cost > 0

    # Multiline/HTML injection in sanitize_anon_display and empty wardrobe + page_size=0 + negative balance
    anon_evil = sanitize_anon_display("Evil\n<script>alert(1)</script>\r\n" + "Я" * 60)
    assert "\n" not in anon_evil and "<script>" not in anon_evil
    dr_empty = format_dressing_room_text(
        user_id=None,
        balance=-1234.0,
        active_items=[],  # wrong container type
        page=float("nan"),
        page_size=0,
        current_time=now,
    )
    assert len(dr_empty) <= 850
    assert "-1,234 ₪" in dr_empty
    assert balance_html_tags(dr_empty) == dr_empty

    full_empty = format_wardrobe_full_card(
        active_items="not json",
        user_id=None,
        balance=float("nan"),
        page=0,
        page_size=0,
        current_time=now,
    )
    assert "0 ₪" in full_empty
    assert balance_html_tags(full_empty) == full_empty

    # 2. stats_generator with corrupted DB list payload and None timers
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    mock_cursor.fetchone.side_effect = [
        (-250.0, "user", now - 100, "", "[1, 2, 3]", 0),
        (0,),
        (0, 0),
    ]
    mock_cursor.fetchall.side_effect = [[], [], [(77, 1)]]
    with patch("stats_generator.connect_stats_db", return_value=mock_conn):
        fetched = stats_generator.fetch_user_stats_data(user_id=77, board_id="b")
    assert fetched["active_items"] == {}
    assert fetched["gear_defense"] == 0

    # 3. stats_generator text & PNG with NaN, out-of-range cringe, multiline Unicode, corrupted badges, and missing TTL crown
    weird_card = stats_generator.UserStatsCardData(
        user_id=None,
        board_id="b\n<b>bad</b>",
        schizo_name="Строка1\nСтрока2\r\n" + "Д" * 80,
        role_name="Юзер\n2",
        custom_prefix="Титул\nс\nпереносом",
        role="user\nadmin",
        posts_count=10,
        rx_received=5,
        rx_given=2,
        mutes_count=0,
        balance=float("nan"),
        cringe_factor=999,
        rank=1,
        total_users=10,
        slang_comment="Коммент\nстрока2",
        fav_board="b\ntest",
        chronotype="Ночной\nсыч",
        post_style="Пасты\nи\nлонгриды",
        avg_len=42,
        approval_pct=100,
        badges="not_a_list",
        active_items={"equipped_head": "hat_crown", "owned_hat_crown": True},
        duel_wins=0,
        duel_losses=0,
    )
    rep_weird = stats_generator._format_text_report(weird_card)
    assert len(rep_weird) <= 1024
    assert "⏳ НЕТ TTL" in rep_weird
    assert "<b>bad</b>" not in rep_weird
    assert "20000" not in rep_weird
    assert balance_html_tags(rep_weird) == rep_weird

    png_weird = stats_generator.draw_user_stats_card(weird_card)
    png_weird.seek(0)
    assert Image.open(png_weird).size == (960, 540)


def test_ui_perk_descriptions_match_real_combat_and_work_formulas():
    """Ensure UI perk strings accurately describe /shoot + /partyvan and work scopes."""
    now = int(time.time())
    items_combat = {
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": now + 3600,
        "equipped_feet": "feet_sneakers",
        "feet_sneakers_expires": now + 3600,
    }
    summary = format_wardrobe_stats_summary(items_combat, current_time=now)
    assert "/shoot и /partyvan" in summary
    assert "/partyvan и /shoot" in summary

    solo_glasses = {
        "equipped_face": "face_wasserman_glasses",
        "face_wasserman_glasses_expires": now + 3600,
    }
    glasses_summary = format_wardrobe_stats_summary(solo_glasses, current_time=now)
    assert "интеллектуальных сменах /work" in glasses_summary


def test_negative_stats_bool_timestamps_tinfoil_rebuy_and_xss_set_names():
    """Verify negative stats never render '+-', bool/Inf/NaN timestamps never activate, and XSS/long set names stay safe."""
    now = int(time.time())

    # 1. Bool / Inf timestamps must not treat item as active or crash with current_time=NaN/True
    bool_items = {
        "equipped_head": "hat_tinfoil",
        "hat_tinfoil_expires": True,
        "tinfoil_hat": True,
        "equipped_torso": "body_cloak",
        "body_cloak_expires": float("inf"),
    }
    assert get_wardrobe_total_stats(bool_items, current_time=float("nan"))["total_defense"] == 0
    assert get_equipped_gear(bool_items, current_time=True) == {"head": None, "torso": None, "face": None, "feet": None}
    exp_bool = get_expired_equipped_gear(bool_items, current_time=True)
    assert exp_bool["head"]["missing_ttl"] is True
    assert exp_bool["torso"]["missing_ttl"] is True

    # 2. Legacy hat_tinfoil with remaining tinfoil_hat stacks on add_item_duration and clears _broken
    legacy_foil = {
        "equipped_head": "hat_tinfoil",
        "tinfoil_hat": now + 7200,
        "hat_tinfoil_durability": 0.0,
        "hat_tinfoil_broken": True,
    }
    add_item_duration(legacy_foil, "hat_tinfoil", 6)
    assert legacy_foil["hat_tinfoil_broken"] is False
    assert legacy_foil["hat_tinfoil_durability"] == 100.0
    assert legacy_foil["hat_tinfoil_expires"] >= now + 8 * 3600 - 10

    # 3. Negative defense/toxicity/sanity formatting + long XSS set name in text & PIL card
    evil_catalog = {
        "hat_cursed_neg": {
            "id": "hat_cursed_neg",
            "slot": "head",
            "defense": -500,
            "toxicity": -40,
            "sanity": -200,
            "name": "💀 Проклятый <script>xss</script>\nШлем",
            "desc": "Минус\n<b>броня</b>",
        }
    }
    evil_sets = {
        "set_xss_long": {
            "id": "set_xss_long",
            "name": "🔥 <script>alert(1)</script>\n" + "СетДлиннейший" * 8,
            "items": ["hat_cursed_neg", "feet_boots"],
            "bonus_desc": "Опасный <b>сет</b>\n" + "описание " * 10,
            "short_desc": "Опасный\n<i>тег</i>",
            "bonus_defense": 0,
        }
    }
    neg_items = {
        "equipped_head": "hat_cursed_neg",
        "hat_cursed_neg_is_permanent": True,
        "equipped_feet": "feet_boots",
        "feet_boots_expires": now + 3600,
    }
    with patch.dict(CLOTHING_CATALOG, evil_catalog, clear=False), patch.dict(SET_BONUSES, evil_sets, clear=False):
        stats_neg = get_wardrobe_total_stats(neg_items, current_time=now)
        assert stats_neg["total_defense"] == -475

        summary_neg = format_wardrobe_stats_summary(neg_items, current_time=now)
        assert "+-" not in summary_neg
        assert "-475" in summary_neg

        inv_neg = format_inventory_equipped_block(neg_items, current_time=now)
        assert "+-" not in inv_neg
        assert "<script>" not in inv_neg
        assert "&lt;script&gt;" in inv_neg
        assert balance_html_tags(inv_neg) == inv_neg

        sets_neg = format_active_set_bonuses_summary(neg_items, current_time=now)
        assert "<script>" not in sets_neg
        assert balance_html_tags(sets_neg) == sets_neg

        dr_neg = format_dressing_room_text(123456, 500.0, neg_items, current_time=now)
        assert len(dr_neg) <= 850
        assert "+-" not in dr_neg
        assert "<script>" not in dr_neg
        assert balance_html_tags(dr_neg) == dr_neg

        # Broken negative item warning must not render (+-500 Брони)
        neg_items["hat_cursed_neg_broken"] = True
        neg_items["hat_cursed_neg_durability"] = 0.0
        warn_neg = get_wardrobe_durability_warnings(neg_items, current_time=now)
        assert any("-500 Брони" in w and "+-" not in w and "<script>" not in w for w in warn_neg)

        # Restore for PIL + stats text check
        neg_items["hat_cursed_neg_broken"] = False
        neg_items["hat_cursed_neg_durability"] = 100.0
        cd = stats_generator.UserStatsCardData(
            user_id=123456,
            board_id="b",
            schizo_name="ТестНег",
            role_name="Анон",
            balance=100.0,
            active_items=neg_items,
            gear_defense=-475,
            gear_toxicity=-25,
            gear_charisma=-10,
            gear_luck=-5,
        )
        rep = stats_generator._format_text_report(cd)
        assert len(rep) <= 1024
        assert "+-" not in rep
        assert "<script>" not in rep
        assert balance_html_tags(rep) == rep

        png = stats_generator.draw_user_stats_card(cd)
        png.seek(0)
        assert Image.open(png).size == (960, 540)


