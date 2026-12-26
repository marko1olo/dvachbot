# -*- coding: utf-8 -*-
"""
tests/test_work_wardrobe_buffs.py — Regression & stress tests for full
wardrobe <-> work_engine SSOT integration, cross-board sync, caps, and corrupted inputs.
"""

import time
from unittest.mock import patch

import pytest

import shared_state
from common.work_engine import (
    MAX_COMBINED_MULTIPLIER,
    MAX_SHIFT_REWARD_CAP,
    _GLOBAL_JOB_TIMERS,
    execute_job_action,
    format_fatigue_recovery_time,
    format_vacancy_dossier,
    get_user_daily_fatigue_info,
    is_night_shift_active,
    reset_job_timer,
)


@pytest.fixture(autouse=True)
def _daytime_and_clean_timers():
    _GLOBAL_JOB_TIMERS.clear()
    with patch("common.work_engine.is_night_shift_active", return_value=False):
        yield
    _GLOBAL_JOB_TIMERS.clear()


def test_golden_sneakers_30pct_cooldown_and_dossier():
    now = int(time.time())
    # courier base cooldown = 900s -> 30% discount = 630s (slippers = 720s)
    elapsed = 650

    items_ok = {
        "work_shifts": 50,
        "equipped_feet": "feet_golden_sneakers",
        "feet_golden_sneakers_expires": now + 3600,
        "work_cooldowns": {"courier": now - elapsed},
    }
    dossier_ok = format_vacancy_dossier("courier", user_shifts=50, current_items=items_ok)
    assert "10 мин." in dossier_ok and "золотых тяг" in dossier_ok

    with patch("random.random", return_value=0.5), patch("random.randint", side_effect=lambda a, b: a):
        succ, reward, msg, _ = execute_job_action("courier", items_ok)
    assert succ is True
    assert reward > 0

    # Broken golden sneakers lose cooldown discount -> blocked at 650s elapsed (needs 900s)
    items_broken = {
        "work_shifts": 50,
        "equipped_feet": "feet_golden_sneakers",
        "feet_golden_sneakers_expires": now + 3600,
        "feet_golden_sneakers_broken": True,
        "feet_golden_sneakers_durability": 0.0,
        "work_cooldowns": {"courier": now - elapsed},
    }
    succ_b, reward_b, msg_b, _ = execute_job_action("courier", items_broken)
    assert succ_b is False
    assert reward_b == 0
    assert "Кулдаун" in msg_b

    # Expired golden sneakers also lose cooldown discount
    items_exp = {
        "work_shifts": 50,
        "equipped_feet": "feet_golden_sneakers",
        "feet_golden_sneakers_expires": now - 10,
        "work_cooldowns": {"courier": now - elapsed},
    }
    succ_e, reward_e, msg_e, _ = execute_job_action("courier", items_exp)
    assert succ_e is False
    assert reward_e == 0
    assert "Кулдаун" in msg_e


def test_hat_golden_crown_and_set_oligarch_with_cap():
    now = int(time.time())

    # 1. Solo hat_golden_crown gives +30% tips on ALL vacancies (including bottles)
    items_crown = {
        "work_shifts": 50,
        "work_cooldowns": {},
        "equipped_head": "hat_golden_crown",
        "hat_golden_crown_expires": now + 3600,
    }
    dossier_c = format_vacancy_dossier("bottles", user_shifts=50, current_items=items_crown)
    assert "Золотая Корона (+30%)" in dossier_c

    with patch("random.random", return_value=0.5), patch("random.randint", return_value=100):
        succ, reward, msg, _ = execute_job_action("bottles", items_crown)
    assert succ is True
    assert reward == 130
    assert "Золотая Корона: +30% чаевых" in msg

    # 2. Full set_oligarch (hat_golden_crown + body_sheikh_mantle) -> +30% crown + +30% set = 1.60x
    items_oligarch = {
        "work_shifts": 50,
        "work_cooldowns": {},
        "equipped_head": "hat_golden_crown",
        "hat_golden_crown_expires": now + 3600,
        "equipped_torso": "body_sheikh_mantle",
        "body_sheikh_mantle_expires": now + 3600,
    }
    dossier_o = format_vacancy_dossier("factory", user_shifts=50, current_items=items_oligarch)
    assert "Сет Олигарха (+30%)" in dossier_o

    with patch("random.random", return_value=0.5), patch("random.randint", return_value=1000):
        succ_o, reward_o, msg_o, _ = execute_job_action("factory", items_oligarch)
    assert succ_o is True
    assert reward_o == 1600
    assert "Золотая Корона: +30% чаевых" in msg_o
    assert "Сет Олигарха: +30% ЗП" in msg_o

    # 3. Night shift x1.5 * 1.60 = 2.40 -> strictly capped at MAX_COMBINED_MULTIPLIER (2.25)
    items_oligarch["work_cooldowns"] = {}
    with patch("common.work_engine.is_night_shift_active", return_value=True), \
         patch("random.random", return_value=0.5), \
         patch("random.randint", return_value=1000):
        succ_n, reward_n, msg_n, _ = execute_job_action("factory", items_oligarch)
    assert succ_n is True
    assert reward_n == int(round(1000 * MAX_COMBINED_MULTIPLIER))
    assert "Ночной тариф x1.5" in msg_n

    # 4. Broken body_sheikh_mantle breaks set_oligarch (keeps crown +30%, drops +30% set)
    items_broken_mantle = {
        "work_shifts": 50,
        "work_cooldowns": {},
        "equipped_head": "hat_golden_crown",
        "hat_golden_crown_expires": now + 3600,
        "equipped_torso": "body_sheikh_mantle",
        "body_sheikh_mantle_expires": now + 3600,
        "body_sheikh_mantle_broken": True,
        "body_sheikh_mantle_durability": 0.0,
    }
    with patch("random.random", return_value=0.5), patch("random.randint", return_value=1000):
        succ_bm, reward_bm, msg_bm, _ = execute_job_action("factory", items_broken_mantle)
    assert succ_bm is True
    assert reward_bm == 1300
    assert "Сет Олигарха" not in msg_bm


def test_body_cyber_suit_and_broken_helmet_fine_immunity():
    now = int(time.time())

    # 1. body_cyber_suit grants 0% fine immunity across high-risk vacancies
    items_cyber = {
        "work_shifts": 1000,
        "work_cooldowns": {},
        "equipped_torso": "body_cyber_suit",
        "body_cyber_suit_expires": now + 3600,
    }
    dossier_cy = format_vacancy_dossier("matrix_architect", user_shifts=1000, current_items=items_cyber)
    assert "0%" in dossier_cy and "Кибер-Костюма" in dossier_cy

    with patch("random.random", return_value=0.00001):  # would normally trigger fail
        succ, reward, msg, _ = execute_job_action("matrix_architect", items_cyber)
    assert succ is True
    assert 0 < reward <= MAX_SHIFT_REWARD_CAP
    assert "Кибер-Костюм: 0% штрафов" in msg

    # 2. Broken body_cyber_suit loses fine immunity
    items_cyber_broken = {
        "work_shifts": 1000,
        "work_cooldowns": {},
        "equipped_torso": "body_cyber_suit",
        "body_cyber_suit_expires": now + 3600,
        "body_cyber_suit_broken": True,
        "body_cyber_suit_durability": 0.0,
    }
    dossier_cy_b = format_vacancy_dossier("matrix_architect", user_shifts=1000, current_items=items_cyber_broken)
    assert "иммунитет" not in dossier_cy_b
    with patch("random.random", return_value=0.00001):
        succ_b, penalty_b, _, _ = execute_job_action("matrix_architect", items_cyber_broken)
    assert succ_b is False
    assert penalty_b > 0

    # 3. Broken hat_helmet loses fine immunity
    items_helm_broken = {
        "work_shifts": 100,
        "work_cooldowns": {},
        "equipped_head": "hat_helmet",
        "hat_helmet_expires": now + 3600,
        "hat_helmet_durability": 0.0,
    }
    with patch("random.random", return_value=0.01):
        succ_hb, pen_hb, _, _ = execute_job_action("sweeper", items_helm_broken)
    assert succ_hb is False
    assert pen_hb > 0


def test_drop_multipliers_and_broken_bag_or_tracksuit():
    now = int(time.time())

    # Active hat_bag + body_tracksuit: 0.08 * (1.5 * 2.0) = 0.24 drop chance
    items_drop = {
        "work_shifts": 50,
        "work_cooldowns": {},
        "equipped_head": "hat_bag",
        "hat_bag_expires": now + 3600,
        "equipped_torso": "body_tracksuit",
        "body_tracksuit_expires": now + 3600,
    }
    dossier_d = format_vacancy_dossier("bottles", user_shifts=50, current_items=items_drop)
    assert "24.0%" in dossier_d

    with patch("random.random", side_effect=[0.5, 0.23, 0.99]):  # 0.23 < 0.24
        succ, _, _, drop = execute_job_action("bottles", items_drop)
    assert succ is True
    assert drop == "trash_lootbox"

    # Broken hat_bag + broken tracksuit drop back to base 0.08 (0.23 does not drop; 0.08 flat does not trigger)
    items_drop_broken = {
        "work_shifts": 50,
        "work_cooldowns": {},
        "equipped_head": "hat_bag",
        "hat_bag_expires": now + 3600,
        "hat_bag_broken": True,
        "equipped_torso": "body_tracksuit",
        "body_tracksuit_expires": now + 3600,
        "body_tracksuit_durability": 0.0,
    }
    with patch("random.random", side_effect=[0.5, 0.15, 0.99]):
        succ_db, _, _, drop_db = execute_job_action("bottles", items_drop_broken)
    assert succ_db is True
    assert drop_db is None


def test_cross_board_sync_and_corrupted_edge_cases():
    uid = 991234
    shared_state.reset_user_work_cooldown(uid)
    reset_job_timer(uid)

    # 1. Cross-board microloan debt + work_cooldowns sync via shared_state
    shared_state.set_user_work_cooldown(uid, "microloan_debt", 1000)
    board_po_items = {"shifts_done": 15, "work_shifts": None}  # legacy shifts_done fallback
    with patch("random.random", return_value=0.5), patch("random.randint", return_value=200):
        succ, reward, msg, _ = execute_job_action("courier", board_po_items, user_id=uid)
    assert succ is True
    assert reward == 160  # 200 - 20% (40)
    assert board_po_items["work_shifts"] == 16
    assert board_po_items["microloan_debt"] == 960
    assert shared_state.get_user_work_cooldowns(uid)["microloan_debt"] == 960

    # Immediate repeat on another board dict is blocked by shared_state/global timer
    board_vg_items = {"work_shifts": 16, "work_cooldowns": {}}
    succ_dup, reward_dup, msg_dup, _ = execute_job_action("courier", board_vg_items, user_id=uid)
    assert succ_dup is False
    assert reward_dup == 0
    assert "Кулдаун" in msg_dup

    # Flash Ultra reset (set_user_work_cooldown -> 0) unlocks immediately even if stale local_ts existed
    shared_state.set_user_work_cooldown(uid, "courier", 0)
    board_vg_items["work_cooldowns"]["courier"] = int(time.time()) - 5
    with patch("random.random", return_value=0.5), patch("random.randint", return_value=200):
        succ_un, reward_un, _, _ = execute_job_action("courier", board_vg_items, user_id=uid)
    assert succ_un is True
    assert reward_un > 0

    shared_state.reset_user_work_cooldown(uid)
    reset_job_timer(uid)

    # 2. NaN / Inf / bool / negative / corrupt types in all work helpers
    assert is_night_shift_active(float("nan")) in (True, False)
    assert is_night_shift_active(True) in (True, False)
    assert format_fatigue_recovery_time(float("nan")) == "0 сек."
    assert format_fatigue_recovery_time(float("inf")) == "0 сек."
    assert format_fatigue_recovery_time(True) == "0 сек."

    fatigue = get_user_daily_fatigue_info(
        {"bottles": [True, False, float("nan"), float("inf"), "bad", time.time() - 50], "123": []},
        now=float("nan"),
    )
    assert fatigue["shifts_today"] == 1
    assert fatigue["efficiency_pct"] == 100

    # Energy / health False & NaN edge cases
    assert execute_job_action("bottles", {"energy": False})[0] is False
    assert execute_job_action("bottles", {"health": False})[0] is False

    corrupt_items = {
        "work_shifts": float("nan"),
        "work_cooldowns": {"bottles": float("nan")},
        "recent_shifts": {"bottles": [True, float("nan"), float("inf"), "bad"]},
        "energy": float("nan"),
        "health": "broken",
        "loan_owed": float("nan"),
        "microloan_debt": float("inf"),
        "equipped_feet": "feet_golden_sneakers",
        "feet_golden_sneakers_expires": float("nan"),
        "equipped_head": "hat_golden_crown",
        "hat_golden_crown_expires": True,
    }
    with patch("random.random", return_value=0.5), patch("random.randint", return_value=20):
        succ_c, reward_c, msg_c, _ = execute_job_action("bottles", corrupt_items)
    assert succ_c is True
    assert reward_c == 20  # corrupted _expires must NOT grant +30% golden crown buff!
    assert corrupt_items["work_shifts"] == 1
