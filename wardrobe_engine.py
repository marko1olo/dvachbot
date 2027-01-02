# -*- coding: utf-8 -*-
"""
wardrobe_engine.py — Dvach Boutique, Avatar Wardrobe & Equipment Engine
4-Tiered Durability & Duration System:
- 🥉 Tier 1: Базовый шмот (7 Дней / 168ч)
- 🥈 Tier 2: Элитный шмот (14 Дней / 336ч)
- 🥇 Tier 3: Легендарный шмот (30 Дней / 720ч)
- 🌟 Tier 4: Лутбокс-Эксклюзив (НАВСЕГДА / Permanent)
Includes dynamic duration stacking, set bonuses, stats and dressing room UI.
"""

import html
import re
import time
import json
import math
from typing import Dict, Any, List, Optional, Tuple, Union
from common.bot_helpers import check_menu_owner, record_menu_owner, get_menu_owner

# -----------------------------------------------------------------------------
# Apparel & Wardrobe Catalog
# -----------------------------------------------------------------------------
CLOTHING_CATALOG = {

    # === ГОЛОВНЫЕ УБОРЫ (HATS) ===
    "hat_tinfoil": {
        "id": "hat_tinfoil",
        "slot": "head",
        "tier": 0,
        "name": "👽 Шапочка из фольги",
        "price": 450,
        "duration_days": 0,
        "duration_hours": 6,
        "defense": 35,
        "toxicity": 0,
        "sanity": 20,
        "desc": "Защита от 5G-излучения, грабежа (/rob) и говна (/shit) на 6 часов."
    },
    "hat_bag": {
        "id": "hat_bag",
        "slot": "head",
        "tier": 1,
        "name": "📦 Пакет из Пятерочки",
        "price": 120,
        "duration_days": 7,
        "duration_hours": 168,
        "defense": 15,
        "toxicity": 5,
        "sanity": 5,
        "desc": "Пакет с дырками для глаз. Дает 8% шанс выбить бесплатный кейс на работе."
    },
    "hat_crown": {
        "id": "hat_crown",
        "slot": "head",
        "tier": 2,
        "name": "👑 Корона VIP-Сыча",
        "price": 350,
        "duration_days": 14,
        "duration_hours": 336,
        "defense": 10,
        "toxicity": 15,
        "sanity": 10,
        "desc": "VIP-статус на 14 дней. Дает +20% к чаевым на всех сменах /work."
    },
    "hat_cat_ears": {
        "id": "hat_cat_ears",
        "slot": "head",
        "tier": 2,
        "name": "🐱 Неко-Ушки (Аниме)",
        "price": 250,
        "duration_days": 14,
        "duration_hours": 336,
        "defense": 5,
        "toxicity": -10,
        "sanity": 30,
        "desc": "Пушистые ушки на 14 дней. +30 к Рассудку и стилю в карточке персонажа."
    },
    "hat_helmet": {
        "id": "hat_helmet",
        "slot": "head",
        "tier": 3,
        "name": "🪖 Шлем ОМОНа",
        "price": 600,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 45,
        "toxicity": 20,
        "sanity": 15,
        "desc": "Титановая броня на 30 дней. 0 штрафов на работе и -50% времени мута."
    },
    "hat_tophat": {
        "id": "hat_tophat",
        "slot": "head",
        "tier": 3,
        "name": "🎩 Цилиндр Джентльмена",
        "price": 500,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 10,
        "toxicity": 10,
        "sanity": 25,
        "desc": "Викторианский цилиндр на 30 дней. +25 к Рассудку и аристократичности."
    },
    "hat_golden_foil": {
        "id": "hat_golden_foil",
        "slot": "head",
        "tier": 4,
        "name": "👑 Золотая шапочка из фольги",
        "price": 1000,
        "duration_days": 0,
        "duration_hours": 0,
        "defense": 50,
        "toxicity": 0,
        "sanity": 50,
        "non_buyable": True,
        "desc": "Уникальный мифический артефакт навсегда. Пассивная защита от грабежа (+25%) и шизо-таблеток."
    },
    "hat_cyber_ushanka": {
        "id": "hat_cyber_ushanka",
        "slot": "head",
        "tier": 4,
        "name": "🛸 Кибер-Ушанка",
        "price": 800,
        "duration_days": 0,
        "duration_hours": 0,
        "defense": 30,
        "toxicity": 15,
        "sanity": 30,
        "non_buyable": True,
        "desc": "Неоновая ушанка силовика будущего навсегда. +30 к Защите и Рассудку, иммунитет к поносу /curse."
    },
    "hat_golden_crown": {
        "id": "hat_golden_crown",
        "slot": "head",
        "tier": 5,
        "name": "👑 Золотая Корона Олигарха",
        "price": 50000,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 40,
        "toxicity": 10,
        "sanity": 45,
        "desc": "Корона из червонного золота с сапфирами на 30 дней. +40 к Защите, +45 к Рассудку, статус 👑👑 и +30% к чаевым на /work."
    },

    # === ОДЕЖДА И ТОРС (TORSO / BODY) ===
    "body_tracksuit": {
        "id": "body_tracksuit",
        "slot": "torso",
        "tier": 1,
        "name": "🩲 Обоссанные треники",
        "price": 180,
        "duration_days": 7,
        "duration_hours": 168,
        "defense": 10,
        "toxicity": 30,
        "sanity": -10,
        "desc": "Три полоски на 7 дней. x2 шанс дропа лута и 25% шанс испуга грабителя."
    },
    "body_wasserman": {
        "id": "body_wasserman",
        "slot": "torso",
        "tier": 2,
        "name": "🦺 Жилетка Вассермана",
        "price": 400,
        "duration_days": 14,
        "duration_hours": 336,
        "defense": 25,
        "toxicity": 5,
        "sanity": 35,
        "desc": "28 карманов на 14 дней. Дает +25% к зарплате во всех сменах /work."
    },
    "body_hoodie": {
        "id": "body_hoodie",
        "slot": "torso",
        "tier": 2,
        "name": "👘 Худи с Аской Лэнгли",
        "price": 350,
        "duration_days": 14,
        "duration_hours": 336,
        "defense": 15,
        "toxicity": 10,
        "sanity": 25,
        "desc": "Толстовка на 14 дней. +25 к Рассудку и олдфажный дух борды."
    },
    "body_straitjacket": {
        "id": "body_straitjacket",
        "slot": "torso",
        "tier": 2,
        "name": "🥼 Смирительная рубашка",
        "price": 220,
        "duration_days": 14,
        "duration_hours": 336,
        "defense": 20,
        "toxicity": 40,
        "sanity": -25,
        "desc": "Рубашка из дурки на 14 дней. +40 к Токсичности постов."
    },
    "body_cloak": {
        "id": "body_cloak",
        "slot": "torso",
        "tier": 3,
        "name": "🧥 Плащ Нео / Анонима",
        "price": 550,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 30,
        "toxicity": 15,
        "sanity": 20,
        "desc": "Кожаный плащ на 30 дней. +30 к Защите и скрытности в киберпространстве."
    },
    "body_dva_ch_mantle": {
        "id": "body_dva_ch_mantle",
        "slot": "torso",
        "tier": 4,
        "name": "👘 Мантия Олдфага (Балахон /b/)",
        "price": 900,
        "duration_days": 0,
        "duration_hours": 0,
        "defense": 35,
        "toxicity": 20,
        "sanity": 50,
        "non_buyable": True,
        "desc": "Олдфажный балахон двачера навсегда. +50 к Рассудку, скрывает баланс от грабителей."
    },
    "body_padishah_mantle": {
        "id": "body_padishah_mantle",
        "slot": "torso",
        "tier": 4,
        "name": "🦹 Мантия Падишаха",
        "price": 2000,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 45,
        "toxicity": 10,
        "sanity": 30,
        "non_buyable": True,
        "desc": "Роскошная мантия из чистого золота. +45 к Защите, 50% шанс отражения грабежей /rob."
    },
    "body_sheikh_mantle": {
        "id": "body_sheikh_mantle",
        "slot": "torso",
        "tier": 5,
        "name": "🦹 Мантия Золотого Падишаха",
        "price": 100000,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 60,
        "toxicity": 5,
        "sanity": 50,
        "desc": "Царская мантия из золотой парчи на 30 дней. +60 к Защите, +50 к Рассудку, скрывает баланс и 50% шанс отражения грабежей /rob."
    },
    "body_cyber_suit": {
        "id": "body_cyber_suit",
        "slot": "torso",
        "tier": 5,
        "name": "🦾 Эксклюзивный Кибер-Костюм",
        "price": 125000,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 70,
        "toxicity": 20,
        "sanity": 60,
        "desc": "Титановый боевой экзоскелет на 30 дней. +70 к Защите, +60 к Рассудку, 0 штрафов на работе и полный стелс баланса."
    },

    # === ЛИЦО И ОЧКИ (FACE / GLASSES) ===
    "face_clown_nose": {
        "id": "face_clown_nose",
        "slot": "face",
        "tier": 1,
        "name": "🤡 Клоунский Нос",
        "price": 150,
        "duration_days": 7,
        "duration_hours": 168,
        "defense": 0,
        "toxicity": 35,
        "sanity": -15,
        "desc": "Красный нос на 7 дней. +35 к Токсичности и троллингу в тредах."
    },
    "face_thug_glasses": {
        "id": "face_thug_glasses",
        "slot": "face",
        "tier": 1,
        "name": "🕶️ Очки Thug Life (2ch)",
        "price": 200,
        "duration_days": 7,
        "duration_hours": 168,
        "defense": 5,
        "toxicity": 20,
        "sanity": 15,
        # Note: casino_bonus_pct is currently cosmetic profile luck (never applied in casino_engine.py
        # so casino house edge stays negative and cannot become a positive-EV printer).
        "desc": "Пиксельные очки на 7 дней. +5% престиж-удачи в карточке /avatar (косм. бонус, не влияет на RTP казино)."
    },
    "face_wasserman_glasses": {
        "id": "face_wasserman_glasses",
        "slot": "face",
        "tier": 2,
        "name": "🥽 Очки Онотоле (Вассермана)",
        "price": 250,
        "duration_days": 14,
        "duration_hours": 336,
        "defense": 10,
        "toxicity": 0,
        "sanity": 30,
        "desc": "Очки эрудита на 14 дней. +15% к зарплате в интеллектуальных сменах /work."
    },
    "face_anon_mask": {
        "id": "face_anon_mask",
        "slot": "face",
        "tier": 3,
        "name": "🎭 Маска Анонимуса (Гая Фокса)",
        "price": 300,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 20,
        "toxicity": 10,
        "sanity": 10,
        "desc": "Маска на 30 дней. Скрывает баланс в карточке персонажа от глаз налётчиков."
    },
    "face_monocle": {
        "id": "face_monocle",
        "slot": "face",
        "tier": 4,
        "name": "⚜️ Платиновый Монокль",
        "price": 1500,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 10,
        "toxicity": 0,
        "sanity": 50,
        "non_buyable": True,
        "desc": "Платиновый монокль олигарха. +10 к Защите, +50 к Рассудку (отображается только в профиле, посты остаются анонимными)."
    },
    "face_cyber_visor": {
        "id": "face_cyber_visor",
        "slot": "face",
        "tier": 5,
        "name": "🥽 Эксклюзивный Кибер-Визор",
        "price": 35000,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 25,
        "toxicity": 15,
        "sanity": 40,
        # Note: casino_bonus_pct is profile-card prestige only; posts remain anonymous.
        "desc": "Неоновый визор кибер-синдиката на 30 дней. +25 к Защите, +40 к Рассудку, +15% престиж-удачи в карточке /avatar (на RTP казино не влияет)."
    },

    # === ОБУВЬ И ПЕДАЛИ (FEET / SHOES) ===
    "feet_slippers": {
        "id": "feet_slippers",
        "slot": "feet",
        "tier": 1,
        "name": "🩴 Сланцы с носками",
        "price": 150,
        "duration_days": 7,
        "duration_hours": 168,
        "defense": 5,
        "toxicity": 15,
        "sanity": 5,
        "desc": "Домашний уют на 7 дней. Сокращает кулдаун смен /work на 20%."
    },
    "feet_boots": {
        "id": "feet_boots",
        "slot": "feet",
        "tier": 2,
        "name": "🥾 Берцы ОМОНа",
        "price": 350,
        "duration_days": 14,
        "duration_hours": 336,
        "defense": 25,
        "toxicity": 15,
        "sanity": 10,
        "desc": "Армейские берцы на 14 дней. Полный иммунитет к броскам говна /shit."
    },
    "feet_sneakers": {
        "id": "feet_sneakers",
        "slot": "feet",
        "tier": 3,
        "name": "👟 Стоптанные берцы (Тяги битарда)",
        "price": 400,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 15,
        "toxicity": 10,
        "sanity": 20,
        "desc": "Стоптанные берцы на 30 дней. 30% шанс успешно съебать при облаве пативэна /partyvan."
    }
    ,
    "feet_golden_sneakers": {
        "id": "feet_golden_sneakers",
        "slot": "feet",
        "tier": 5,
        "name": "👟 Золотые Тяги Олигарха",
        "price": 75000,
        "duration_days": 30,
        "duration_hours": 720,
        "defense": 30,
        "toxicity": 10,
        "sanity": 35,
        "desc": "Бархатные тяги с позолотой на 30 дней. +30 к Защите, 40% шанс уворота от /partyvan и /shoot, сокращение кулдауна /work на 30%."
    }
}

WARDROBE_CATALOG = CLOTHING_CATALOG

# -----------------------------------------------------------------------------
# SET BONUSES
# -----------------------------------------------------------------------------
SET_BONUSES = {
    "set_wasserman": {
        "id": "set_wasserman",
        "name": "🦺 Сет «Анатолий Вассерман / Онотоле»",
        "items": ["body_wasserman", "face_wasserman_glasses"],
        "bonus_desc": "+40% к зарплате на всех сменах /work и полный иммунитет к проклятию шизы.",
        "short_desc": "+40% ЗП, иммунитет к шизе",
        "salary_mult": 1.40,
        "schizo_immunity": True,
        "bonus_defense": 20,
        "bonus_sanity": 30
    },
    "set_riot_police": {
        "id": "set_riot_police",
        "name": "🪖 Сет «Силовик ОМОНа»",
        "items": ["hat_helmet", "feet_boots"],
        "bonus_desc": "-70% ко времени мута от выстрела, 0 штрафов на работе и иммунитет к говну.",
        "short_desc": "-70% мут, 0 штрафов, иммун к говну",
        "mute_reduction_pct": 70,
        "shit_immunity": True,
        "work_fine_immunity": True,
        "bonus_defense": 35
    },
    "set_anime_hikka": {
        "id": "set_anime_hikka",
        "name": "👘 Сет «Труъ-Хикка Анимешник»",
        "items": ["hat_cat_ears", "body_hoodie"],
        "bonus_desc": "+50 к Рассудку персонажа и 2x шанс выпадения редких лутбоксов на работе.",
        "short_desc": "+50 Рассудок, 2x лутбоксы",
        "lootbox_2x_chance": True,
        "bonus_sanity": 50,
        "bonus_toxicity": -15
    },
    "set_gop_skuf": {
        "id": "set_gop_skuf",
        "name": "🩲 Сет «Подъездный Сыч»",
        "items": ["hat_crown", "body_tracksuit"],
        "bonus_desc": "40% шанс отпугнуть грабителя в /rob и +35% к чаевым на работе.",
        "short_desc": "40% испуг /rob, +35% чаевые",
        "rob_fear_chance": 0.40,
        "tips_mult": 1.35,
        "bonus_toxicity": 25
    },
    "set_ward6": {
        "id": "set_ward6",
        "name": "🥼 Сет «Палата №6 / Шизофреник»",
        "items": ["body_straitjacket", "hat_tinfoil"],
        "bonus_desc": "Абсолютная невосприимчивость к Слабительному и Шизо-таблеткам.",
        "short_desc": "Иммунитет к слабительному и шизе",
        "laxative_immunity": True,
        "schizo_immunity": True,
        "bonus_toxicity": 40
    },
    "set_neo": {
        "id": "set_neo",
        "name": "🕶️ Сет «Избранный / Нео»",
        "items": ["body_cloak", "face_anon_mask"],
        # Note: casino_bonus_pct is profile-card prestige only (never applied in casino_engine.py).
        "bonus_desc": "+50 к Защите, скрытность баланса от налётов, +25% к ЗП на работе и +20% престиж-удачи в карточке /avatar.",
        "short_desc": "+50 Защита, скрытность, +25% ЗП",
        "salary_mult": 1.25,
        "casino_bonus_pct": 20,
        "stealth": True,
        "bonus_defense": 50,
        "bonus_sanity": 30
    }
    ,
    "set_oligarch": {
        "id": "set_oligarch",
        "name": "👑 Сет «Шекелевый Олигарх»",
        "items": ["hat_golden_crown", "body_sheikh_mantle"],
        # Note: compact_post_icon is rendered in stats_generator.py (/avatar profile), not in anonymous post headers.
        "bonus_desc": "+50 к Защите, скрытность от налётов, 50% шанс отражения /rob, +30% к зарплате /work и королевский значок 👑👑 в профиле /avatar.",
        "short_desc": "+50 Защита, скрытность, 50% отражение /rob, +30% ЗП",
        "salary_mult": 1.30,
        "stealth": True,
        "bonus_defense": 50,
        "bonus_sanity": 50
    },
    "set_cyber_syndicate": {
        "id": "set_cyber_syndicate",
        "name": "🛸 Сет «Кибер-Синдикат»",
        "items": ["face_cyber_visor", "body_cyber_suit"],
        # Note: casino_bonus_pct and compact_post_icon are profile-card prestige only (/avatar), not RTP or post headers.
        "bonus_desc": "+50 к Защите, 50% уворот от пативэна, +25% престиж-удачи в /avatar, стелс и значок 🛸 в профиле.",
        "short_desc": "+50 Защита, 50% уворот, стелс, 🛸 в /avatar",
        "evasion_chance": 0.50,
        "casino_bonus_pct": 25,
        "stealth": True,
        "bonus_defense": 50,
        "bonus_sanity": 40
    }
}

SET_ACHIEVEMENT_MAP = {
    "set_wasserman": "ach_set_wasserman",
    "set_riot_police": "ach_set_riot",
    "set_anime_hikka": "ach_set_anime",
    "set_gop_skuf": "ach_set_skuf",
    "set_ward6": "ach_set_ward6",
    "set_neo": "ach_set_neo",
}


def get_active_set_bonus(active_items: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Returns the primary active set bonus or None."""
    sets = get_active_set_bonuses(active_items)
    return sets[0] if sets else None


def add_item_duration(active_items: Dict[str, Any], item_id: str, dur_hours: int, is_permanent: bool = False):
    """
    Stacks duration cleanly onto active_items and restores full 100% intact durability
    whenever a fresh copy of the item is purchased, unboxed, or awarded.
    """
    if not isinstance(active_items, dict) or not item_id:
        return
    now = int(time.time())
    active_items[f"owned_{item_id}"] = True
    active_items[f"{item_id}_durability"] = 100.0
    active_items[f"{item_id}_broken"] = False
    active_items.pop(f"{item_id}_unequipped_reason", None)
    if isinstance(active_items.get(item_id), dict):
        active_items[item_id]["durability"] = 100.0
        active_items[item_id]["broken"] = False

    if is_permanent:
        active_items[f"{item_id}_is_permanent"] = True
        active_items.pop(f"{item_id}_expires", None)
        return

    if _parse_safe_bool(active_items.get(f"{item_id}_is_permanent")):
        return  # Already permanent, no need to add timer

    hours_val = max(0, int(_parse_safe_float(dur_hours, default=0.0)))
    current_exp = _parse_safe_float(active_items.get(f"{item_id}_expires"), default=0.0)
    if item_id == "hat_tinfoil":
        current_exp = max(
            current_exp,
            _parse_safe_float(active_items.get("tinfoil_hat"), default=0.0),
            _parse_safe_float(active_items.get("tinfoil_until"), default=0.0),
        )
    base_start = current_exp if current_exp > now else now
    active_items[f"{item_id}_expires"] = int(base_start) + hours_val * 3600


def _safe_dict_payload(payload: Any) -> Optional[Dict[str, Any]]:
    """Safely extracts a mutable dictionary from dict or JSON string payload, or returns None."""
    if payload is None:
        return None
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
        return None
    if isinstance(payload, dict):
        return payload
    return None


def is_wardrobe_item_broken(active_items: Any, item_id: str) -> bool:
    """
    Checks whether an equipped wardrobe item is broken (durability <= 0.0 or broken flag set).
    """
    items_dict = _safe_dict_payload(active_items)
    if not items_dict or not item_id:
        return False
    dur = items_dict.get(f"{item_id}_durability")
    if isinstance(items_dict.get(item_id), dict):
        dur = items_dict[item_id].get("durability", dur)
    if dur is not None:
        parsed_dur = _parse_safe_float(dur, default=100.0)
        if parsed_dur <= 0.0:
            return True
    if _parse_safe_bool(items_dict.get(f"{item_id}_broken", False)):
        return True
    if isinstance(items_dict.get(item_id), dict) and _parse_safe_bool(items_dict[item_id].get("broken", False)):
        return True
    return False


def _parse_safe_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(val, (int, float)):
        return not (math.isnan(val) or val == 0)
    return bool(val)


def _clean_singleline(text: Any) -> str:
    if text is None:
        return ""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(text)).strip()


def _parse_safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return default
        return num
    except (ValueError, TypeError):
        return default


def _resolve_now(current_time: Optional[Any] = None) -> int:
    if current_time is None or isinstance(current_time, bool):
        return int(time.time())
    return int(_parse_safe_float(current_time, default=time.time()))


def _format_signed_int(val: Any) -> str:
    num = int(_parse_safe_float(val, default=0.0))
    return f"+{num}" if num > 0 else str(num)


def _format_duration_ago(seconds: Any) -> str:
    sec = max(0, int(_parse_safe_float(seconds, default=0.0)))
    if sec >= 10 * 365 * 86400:
        return "давно"
    days = sec // 86400
    hours = (sec % 86400) // 3600
    mins = (sec % 3600) // 60
    if days >= 1:
        return f"{days}д {hours}ч"
    if hours >= 1:
        return f"{hours}ч {mins}м"
    if mins >= 1:
        return f"{mins} мин"
    return "меньше минуты"


def _extract_item_durability(items_dict: Dict[str, Any], item_id: str) -> Tuple[float, bool]:
    """Returns (clamped_durability_0_to_100, is_broken) for item_id."""
    dur = items_dict.get(f"{item_id}_durability")
    if isinstance(items_dict.get(item_id), dict):
        dur = items_dict[item_id].get("durability", dur)
    curr_dur = 100.0 if dur is None else _parse_safe_float(dur, default=100.0)
    curr_dur = max(0.0, min(100.0, curr_dur))
    is_broken = is_wardrobe_item_broken(items_dict, item_id) or curr_dur <= 0.0
    return curr_dur, is_broken


def _resolve_item_expiry_state(
    items_dict: Dict[str, Any],
    item_id: str,
    now: int,
) -> Tuple[bool, bool, float, bool]:
    """
    Resolves (is_permanent, has_expiry_ts, expires_ts, is_active) for an item.
    Items without _expires and without _is_permanent are strictly inactive, except
    hat_tinfoil legacy/shop alias keys (tinfoil_hat / tinfoil_until) which pharma/lootbox
    write alongside or after boutique hat_tinfoil_expires.
    """
    is_perm = _parse_safe_bool(items_dict.get(f"{item_id}_is_permanent", False))
    raw_exp = items_dict.get(f"{item_id}_expires")
    has_exp = f"{item_id}_expires" in items_dict and raw_exp is not None
    expires = _parse_safe_float(raw_exp, default=0.0) if has_exp else 0.0

    if not is_perm and item_id == "hat_tinfoil":
        tf_until = max(
            _parse_safe_float(items_dict.get("tinfoil_hat"), default=0.0),
            _parse_safe_float(items_dict.get("tinfoil_until"), default=0.0),
        )
        if tf_until > 0.0:
            has_exp = True
            expires = max(expires, tf_until)

    is_active = bool(is_perm or (has_exp and expires > now))
    return is_perm, has_exp, expires, is_active


def _format_remaining_duration(
    expires: float,
    now: int,
    is_perm: bool,
    has_exp: bool,
    default_active_label: str = "активен",
) -> Tuple[str, int]:
    """Returns (human_duration_label, expires_in_hours)."""
    if is_perm:
        return "🌟 Навсегда", 0
    if not has_exp:
        return default_active_label, 0
    rem_sec = max(0, int(expires) - now)
    exp_hours = int(rem_sec // 3600)
    days = rem_sec // 86400
    hours = (rem_sec % 86400) // 3600
    mins = (rem_sec % 3600) // 60
    if days >= 1:
        return f"{days}д {hours}ч", exp_hours
    if hours >= 1:
        return f"{hours}ч {mins}м", exp_hours
    return f"{mins} мин", exp_hours


def get_equipped_gear(active_items: Any, current_time: Optional[int] = None) -> Dict[str, Optional[Dict[str, Any]]]:
    """
    Extracts currently equipped wardrobe items from active_items dictionary across all slots.
    Enriches item dictionaries with live durability, broken status, duration label, and repair cost.
    """
    equipped = {
        "head": None,
        "torso": None,
        "face": None,
        "feet": None
    }
    items_dict = _safe_dict_payload(active_items)
    if not items_dict:
        return equipped

    now = _resolve_now(current_time)

    for slot in equipped.keys():
        eq_id = items_dict.get(f"equipped_{slot}")
        if eq_id and isinstance(eq_id, str) and eq_id in CLOTHING_CATALOG:
            is_perm, has_exp, expires, is_active = _resolve_item_expiry_state(items_dict, eq_id, now)
            if is_active:
                item_copy = dict(CLOTHING_CATALOG[eq_id])
                curr_dur, is_broken = _extract_item_durability(items_dict, eq_id)
                dur_label, exp_hours = _format_remaining_duration(expires, now, is_perm, has_exp)

                item_copy["durability"] = curr_dur
                item_copy["broken"] = is_broken
                item_copy["is_broken"] = is_broken
                item_copy["is_permanent"] = is_perm
                item_copy["expires"] = expires
                item_copy["expires_in_hours"] = exp_hours
                item_copy["duration_label"] = dur_label
                item_copy["repair_cost"] = calculate_item_repair_cost(eq_id, curr_dur)
                equipped[slot] = item_copy

    return equipped


def get_expired_equipped_gear(
    active_items: Any,
    current_time: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Returns equipped wardrobe slots that are currently inactive: either genuinely expired
    (0 < expires <= now) or missing an active TTL (not permanent and no valid _expires > 0).
    Distinguishes missing_ttl=True from is_expired=True so never-activated items (e.g. hat_crown
    via /buy prefix or legacy records with ts=0) are never labeled as expired 56 years ago.
    """
    expired: Dict[str, Dict[str, Any]] = {}
    items_dict = _safe_dict_payload(active_items)
    if not items_dict:
        return expired

    now = _resolve_now(current_time)

    for slot in ("head", "torso", "face", "feet"):
        eq_id = items_dict.get(f"equipped_{slot}")
        if not eq_id or not isinstance(eq_id, str) or eq_id not in CLOTHING_CATALOG:
            continue

        is_perm, has_exp, expires, is_active = _resolve_item_expiry_state(items_dict, eq_id, now)
        if is_active:
            continue

        item_copy = dict(CLOTHING_CATALOG[eq_id])
        curr_dur, is_broken = _extract_item_durability(items_dict, eq_id)
        is_missing_ttl = (not has_exp) or (expires <= 0.0)

        if is_missing_ttl:
            ago_sec = 0
            expired_label = "⏳ НЕТ TTL (не активировано)"
            duration_label = "⏳ НЕТ TTL"
        else:
            # Guard against absurd 50+ year deltas on synthetic epoch timestamps (e.g. ts=1)
            plausible = not (now >= 1_500_000_000 and expires < 1_000_000_000)
            ago_sec = max(0, int(now - expires)) if plausible else 0
            if 60 <= ago_sec < 10 * 365 * 86400:
                expired_label = f"⌛ ПРОСРОЧЕНО ({_format_duration_ago(ago_sec)} назад)"
            else:
                expired_label = "⌛ ПРОСРОЧЕНО"
            duration_label = "⌛ ПРОСРОЧЕНО"

        item_copy["slot"] = slot
        item_copy["durability"] = curr_dur
        item_copy["broken"] = is_broken
        item_copy["is_broken"] = is_broken
        item_copy["is_permanent"] = False
        item_copy["missing_ttl"] = is_missing_ttl
        item_copy["is_expired"] = not is_missing_ttl
        item_copy["expired"] = not is_missing_ttl
        item_copy["expires"] = expires
        item_copy["expired_ago_sec"] = ago_sec
        item_copy["expired_label"] = expired_label
        item_copy["duration_label"] = duration_label
        item_copy["repair_cost"] = calculate_item_repair_cost(eq_id, curr_dur)
        expired[slot] = item_copy

    return expired


def get_wardrobe_total_stats(active_items: Optional[Any], current_time: Optional[int] = None) -> Dict[str, Any]:
    """
    Единый авторитетный расчет всех боевых, экономических и социальных характеристик
    экипированного гардероба с обязательной валидацией срока годности (is_permanent or expires > now).
    """
    default_stats = {
        "total_defense": 0,
        "total_toxicity": 0,
        "total_sanity": 0,
        "rob_deflect_chance": 0.0,
        "rob_stolen_reduction_pct": 0.0,
        "rob_fear_chance": 0.0,
        "evasion_chance": 0.0,
        "mute_reduction_pct": 0,
        "debuff_reduction_pct": 0.0,
        "shit_immunity": False,
        "laxative_immunity": False,
        "schizo_immunity": False,
        "work_fine_immunity": False,
        "salary_mult": 1.0,
        "tips_mult": 1.0,
        "cooldown_mult": 1.0,
        "lootbox_flat_chance": 0.0,
        "lootbox_drop_mult": 1.0,
        "casino_bonus_pct": 0,
        "compact_post_icon": "",
        "stealth_profile": False,
        "active_set_name": None,
        "active_set_desc": None,
        "equipped_items_summary": "(Ничего не надето)"
    }

    items_dict = _safe_dict_payload(active_items)
    if not items_dict:
        return default_stats

    now = _resolve_now(current_time)

    # 1. Determine active equipped items (TTL validation: is_permanent or expires > now)
    equipped: Dict[str, Dict[str, Any]] = {}
    for slot in ("head", "torso", "face", "feet"):
        item_id = items_dict.get(f"equipped_{slot}")
        if item_id and isinstance(item_id, str) and item_id in CLOTHING_CATALOG:
            _, _, _, is_active = _resolve_item_expiry_state(items_dict, item_id, now)
            if is_active:
                equipped[slot] = CLOTHING_CATALOG[item_id]


    # 2. Identify functional items (not broken) and active sets
    functional_equipped: Dict[str, Dict[str, Any]] = {}
    for slot, item in equipped.items():
        if not is_wardrobe_item_broken(items_dict, item["id"]):
            functional_equipped[slot] = item

    equipped_ids = {item["id"] for item in functional_equipped.values()}
    active_sets = []
    for set_id, set_info in SET_BONUSES.items():
        if set_id == "set_neo":
            if "body_cloak" in equipped_ids and bool({"face_anon_mask", "face_thug_glasses"} & equipped_ids):
                active_sets.append(set_info)
        else:
            if all(req in equipped_ids for req in set_info["items"]):
                active_sets.append(set_info)

    primary_set = active_sets[0] if active_sets else None
    active_set_ids = {s.get("id") for s in active_sets}

    # 3. Sum RPG Stats (functional items and active sets only)
    tot_def = sum(item.get("defense", 0) for item in functional_equipped.values())
    tot_tox = sum(item.get("toxicity", 0) for item in functional_equipped.values())
    tot_san = sum(item.get("sanity", 0) for item in functional_equipped.values())
    for s in active_sets:
        tot_def += s.get("bonus_defense", s.get("defense", 0))
        tot_tox += s.get("bonus_toxicity", s.get("toxicity", 0))
        tot_san += s.get("bonus_sanity", s.get("sanity", 0))

    # 4. Robbery formulas
    has_padishah = bool(functional_equipped.get("torso") and functional_equipped["torso"]["id"] in ("body_padishah_mantle", "body_sheikh_mantle"))
    has_golden_foil = bool(functional_equipped.get("head") and functional_equipped["head"]["id"] == "hat_golden_foil")

    # Scaled deflection formula
    # Deflection scaling: rob_deflect = min(0.75, max(0.0, round(tot_def * 0.005, 4)))
    # If set bonus is active (e.g. bonus_defense > 0 or tier set), allow deflect up to 0.85 (85%)
    has_set_bonus = bool(active_sets and len(active_sets) > 0)
    max_deflect_cap = 0.85 if has_set_bonus else 0.75

    rob_deflect = min(max_deflect_cap, max(0.0, round(tot_def * 0.005, 4)))
    if has_golden_foil:
        rob_deflect = max(rob_deflect, 0.25)
    if has_padishah:
        rob_deflect = max(rob_deflect, 0.50)
    rob_deflect = min(max_deflect_cap, rob_deflect)

    # stolen_reduction = min(0.60, max(0.0, Def / 200.0))
    rob_stolen_red = min(0.60, max(0.0, round(tot_def / 200.0, 4)))
    # fear chance: 40% for set_gop_skuf, 25% for body_tracksuit
    has_skuf_set = bool("set_gop_skuf" in active_set_ids or "set_skuf" in active_set_ids)
    has_tracksuit = bool(functional_equipped.get("torso") and functional_equipped["torso"]["id"] == "body_tracksuit")
    rob_fear = 0.40 if has_skuf_set else (0.25 if has_tracksuit else 0.0)

    # 5. Combat evasion & mute reduction
    has_golden_sneakers = bool(functional_equipped.get("feet") and functional_equipped["feet"]["id"] == "feet_golden_sneakers")
    has_sneakers = bool(functional_equipped.get("feet") and functional_equipped["feet"]["id"] in ("feet_sneakers", "feet_golden_sneakers"))
    evasion = 0.40 if has_golden_sneakers else (0.30 if has_sneakers else 0.0)
    for s in active_sets:
        if s.get("evasion_chance"):
            evasion = max(evasion, s["evasion_chance"])

    has_riot_set = bool("set_riot_police" in active_set_ids or "set_omon" in active_set_ids)
    has_helmet = bool(functional_equipped.get("head") and functional_equipped["head"]["id"] == "hat_helmet")
    mute_red = 70 if has_riot_set else (50 if has_helmet else 0)

    # 6. Debuff reduction & Immunities
    # debuff_reduction_pct = min(0.60, max(0, Sanity) * 0.006)
    debuff_red = min(0.60, round(max(0, tot_san) * 0.006, 4))
    has_boots = bool(functional_equipped.get("feet") and functional_equipped["feet"]["id"] == "feet_boots")
    shit_imm = bool(has_boots or has_riot_set or has_golden_foil)

    has_ward6 = bool("set_ward6" in active_set_ids)
    has_wasserman = bool("set_wasserman" in active_set_ids or "set_onotole" in active_set_ids)
    has_cyber_ushanka = bool(functional_equipped.get("head") and functional_equipped["head"]["id"] == "hat_cyber_ushanka")
    lax_imm = bool(has_ward6 or has_cyber_ushanka or has_golden_foil)
    schizo_imm = bool(has_ward6 or has_wasserman or has_golden_foil)
    has_cyber_suit = bool(functional_equipped.get("torso") and functional_equipped["torso"]["id"] == "body_cyber_suit")
    work_fine_imm = bool(has_helmet or has_riot_set or has_cyber_suit)

    # 7. Work bonuses
    has_neo = bool("set_neo" in active_set_ids)
    if has_wasserman:
        sal_mult = 1.40
    else:
        bonus = 0.0
        if functional_equipped.get("torso") and functional_equipped["torso"]["id"] == "body_wasserman":
            bonus += 0.25
        if functional_equipped.get("face") and functional_equipped["face"]["id"] == "face_wasserman_glasses":
            bonus += 0.15
        sal_mult = round(1.0 + bonus, 2)

    if has_neo:
        sal_mult = round(sal_mult + 0.25, 2)
    for s in active_sets:
        if s.get("salary_mult") and s.get("id") not in ("set_wasserman", "set_neo"):
            sal_mult = round(sal_mult + (s["salary_mult"] - 1.0), 2)

    has_golden_crown = bool(functional_equipped.get("head") and functional_equipped["head"]["id"] == "hat_golden_crown")
    if has_skuf_set:
        tips_mult = 1.35
    elif has_golden_crown:
        tips_mult = 1.30
    elif functional_equipped.get("head") and functional_equipped["head"]["id"] == "hat_crown":
        tips_mult = 1.20
    else:
        tips_mult = 1.0

    has_golden_sneakers = bool(functional_equipped.get("feet") and functional_equipped["feet"]["id"] == "feet_golden_sneakers")
    has_slippers = bool(functional_equipped.get("feet") and functional_equipped["feet"]["id"] in ("feet_slippers", "feet_golden_sneakers"))
    cool_mult = 0.70 if has_golden_sneakers else (0.80 if has_slippers else 1.0)

    has_bag = bool(functional_equipped.get("head") and functional_equipped["head"]["id"] == "hat_bag")
    loot_flat = 0.08 if has_bag else 0.0

    has_hikka = bool("set_anime_hikka" in active_set_ids or "set_anime" in active_set_ids)
    loot_mult = 2.0 if has_hikka else 1.0

    has_thug = bool(functional_equipped.get("face") and functional_equipped["face"]["id"] == "face_thug_glasses")
    has_visor = bool(functional_equipped.get("face") and functional_equipped["face"]["id"] == "face_cyber_visor")
    casino_bonus = 20 if has_neo else (15 if has_visor else (5 if has_thug else 0))
    for s in active_sets:
        if s.get("casino_bonus_pct"):
            casino_bonus = max(casino_bonus, s["casino_bonus_pct"])

    # 8. Social visibility icon
    set_icons = {
        "set_wasserman": "🦺 ",
        "set_riot_police": "🪖 ",
        "set_anime_hikka": "🐱 ",
        "set_gop_skuf": "👑 ",
        "set_ward6": "🥼 ",
        "set_neo": "🕶️ ",
        "set_oligarch": "👑👑 ",
        "set_cyber_syndicate": "🛸 ",
    }
    head_icons = {
        "hat_tinfoil": "👽 ",
        "hat_crown": "👑 ",
        "hat_golden_crown": "👑👑 ",
        "hat_cat_ears": "🐱 ",
        "hat_helmet": "🪖 ",
        "hat_tophat": "🎩 ",
        "hat_bag": "📦 ",
        "hat_golden_foil": "👑 ",
        "hat_cyber_ushanka": "🛸 ",
        "face_anon_mask": "🎭 ",
        "face_clown_nose": "🤡 ",
        "face_thug_glasses": "🕶️ ",
        "face_monocle": "⚜️ ",
        "face_cyber_visor": "🥽 ",
    }
    compact_icon = ""
    if primary_set and primary_set.get("id") in set_icons:
        compact_icon = set_icons[primary_set["id"]]
    elif functional_equipped.get("head") and functional_equipped["head"]["id"] in head_icons:
        compact_icon = head_icons[functional_equipped["head"]["id"]]
    elif functional_equipped.get("face") and functional_equipped["face"]["id"] in head_icons:
        compact_icon = head_icons[functional_equipped["face"]["id"]]

    has_anon_mask = bool(functional_equipped.get("face") and functional_equipped["face"]["id"] == "face_anon_mask")
    has_mantle = bool(functional_equipped.get("torso") and functional_equipped["torso"]["id"] in ("body_dva_ch_mantle", "body_padishah_mantle", "body_sheikh_mantle", "body_cyber_suit"))
    stealth = bool(has_anon_mask or has_neo or has_mantle or any(s.get("stealth") for s in active_sets))

    eq_summary_parts = []
    for item in equipped.values():
        if is_wardrobe_item_broken(items_dict, item["id"]):
            eq_summary_parts.append(f"{item['name']} (СЛОМАНО)")
        else:
            eq_summary_parts.append(item["name"])
    eq_summary = ", ".join(eq_summary_parts) if eq_summary_parts else "(Ничего не надето)"

    return {
        "total_defense": tot_def,
        "total_toxicity": tot_tox,
        "total_sanity": tot_san,
        "rob_deflect_chance": rob_deflect,
        "rob_stolen_reduction_pct": rob_stolen_red,
        "rob_fear_chance": rob_fear,
        "evasion_chance": evasion,
        "mute_reduction_pct": mute_red,
        "debuff_reduction_pct": debuff_red,
        "shit_immunity": shit_imm,
        "laxative_immunity": lax_imm,
        "schizo_immunity": schizo_imm,
        "work_fine_immunity": work_fine_imm,
        "salary_mult": sal_mult,
        "tips_mult": tips_mult,
        "cooldown_mult": cool_mult,
        "lootbox_flat_chance": loot_flat,
        "lootbox_drop_mult": loot_mult,
        "casino_bonus_pct": casino_bonus,
        "compact_post_icon": compact_icon,
        "stealth_profile": stealth,
        "active_set_name": primary_set["name"] if primary_set else None,
        "active_set_desc": primary_set.get("bonus_desc") if primary_set else None,
        "equipped_items_summary": eq_summary,
    }


def get_active_set_bonuses(active_items: Dict[str, Any], current_time: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Checks if equipped gear forms any complete sets and returns active bonuses.
    Broken items (durability <= 0.0 or broken=True) do not contribute to set bonuses.
    """
    equipped = get_equipped_gear(active_items, current_time=current_time)
    items_dict = _safe_dict_payload(active_items) or {}
    equipped_ids = {
        item["id"] for item in equipped.values()
        if item and not is_wardrobe_item_broken(items_dict, item["id"])
    }

    active_sets = []
    for set_id, set_info in SET_BONUSES.items():
        if set_id == "set_neo":
            if "body_cloak" in equipped_ids and bool({"face_anon_mask", "face_thug_glasses"} & equipped_ids):
                active_sets.append(set_info)
        else:
            if all(req_item in equipped_ids for req_item in set_info["items"]):
                active_sets.append(set_info)
    return active_sets


def get_owned_wardrobe_items(active_items: Any, current_time: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Returns a list of all unexpired/permanent clothing items owned by the user.
    """
    items_dict = _safe_dict_payload(active_items)
    if not items_dict:
        return []

    now = _resolve_now(current_time)
    owned = []
    for item_id, item_info in CLOTHING_CATALOG.items():
        is_owned = bool(items_dict.get(f"owned_{item_id}", False))
        is_perm, has_exp, expires, is_active = _resolve_item_expiry_state(items_dict, item_id, now)

        # Check active ownership
        if is_owned and is_active:
            info = dict(item_info)
            info["is_equipped"] = (
                items_dict.get(f"equipped_{item_info['slot']}") == item_id
            )
            info["is_permanent"] = is_perm
            dur_label, exp_hours = _format_remaining_duration(expires, now, is_perm, has_exp)
            info["duration_label"] = dur_label
            info["expires_in_hours"] = exp_hours

            curr_dur, is_broken = _extract_item_durability(items_dict, item_id)
            info["durability"] = curr_dur
            info["broken"] = is_broken
            info["is_broken"] = is_broken
            info["repair_cost"] = calculate_item_repair_cost(item_id, curr_dur)
            owned.append(info)
    return owned


def _normalize_item_text(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _find_clothing_item(query: str) -> Tuple[Optional[str], Optional[dict]]:
    if not query:
        return None, None
    if query in CLOTHING_CATALOG:
        return query, CLOTHING_CATALOG[query]
    q_norm = _normalize_item_text(query)
    for cid, cinfo in CLOTHING_CATALOG.items():
        c_norm = _normalize_item_text(cinfo.get("name", ""))
        cid_norm = _normalize_item_text(cid)
        if q_norm == cid_norm or q_norm == c_norm or (len(q_norm) >= 3 and (q_norm in c_norm or c_norm in q_norm or q_norm in cid_norm)):
            return cid, cinfo
    return None, None


def equip_item(active_items: Any, item_id: str) -> Tuple[bool, str]:
    """
    Equips an owned item into its respective slot.
    """
    if not isinstance(active_items, dict):
        return False, "Неверный формат инвентаря."

    item = CLOTHING_CATALOG.get(item_id)
    if not item:
        resolved_id, resolved_item = _find_clothing_item(item_id)
        if resolved_item:
            item_id = resolved_id
            item = resolved_item
    if not item:
        return False, "Предмет не найден в каталоге."

    slot = item["slot"]
    now = int(time.time())
    is_perm, has_exp, _expires, is_active = _resolve_item_expiry_state(active_items, item_id, now)

    if not is_perm:
        if has_exp and not is_active:
            return False, "Срок действия этого предмета истек! Продли его в Бутике одежды."
        if not has_exp and item.get("duration_hours", 0) > 0:
            if not active_items.get(f"owned_{item_id}"):
                return False, "У тебя нет этого предмета в гардеробе."
            return False, "Срок действия этого предмета не активирован (истек или без TTL)! Активируй его в Бутике одежды."

    if not active_items.get(f"owned_{item_id}") and not is_perm:
        return False, "У тебя нет этого предмета в гардеробе."

    active_items[f"equipped_{slot}"] = item_id

    # Check if a set bonus was activated
    sets = get_active_set_bonuses(active_items)
    set_note = ""
    for s in sets:
        in_set = (item_id in s["items"]) or (s.get("id") == "set_neo" and item_id in ("body_cloak", "face_anon_mask", "face_thug_glasses"))
        if in_set:
            bonus_short = s.get("short_desc") or s.get("bonus_desc", "")
            set_note = f"\n✨ СЕТ: {s['name']}! {bonus_short}"

            # Unlock set achievement
            target_ach = SET_ACHIEVEMENT_MAP.get(s["id"])
            if target_ach:
                import achievements_engine
                unlocked, ach_info = achievements_engine.check_and_unlock_achievement(active_items, target_ach)
                if unlocked and ach_info:
                    set_note += f"\n🏆 Достижение: {ach_info['name']}!"

    msg = f"Ты успешно надел <b>{item['name']}</b>!{set_note}"
    if is_wardrobe_item_broken(active_items, item_id):
        msg += f"\n⚠️ Сломано (0%) — почини: /repair {item_id}"
    if len(msg) > 190:
        msg = msg[:187] + "..."
    return True, msg


SLOT_SYNONYMS: Dict[str, str] = {
    "head": "head",
    "голова": "head",
    "шапка": "head",
    "шляпа": "head",
    "головной_убор": "head",
    "torso": "torso",
    "торс": "torso",
    "тело": "torso",
    "body": "torso",
    "одежда": "torso",
    "туловище": "torso",
    "face": "face",
    "лицо": "face",
    "очки": "face",
    "маска": "face",
    "feet": "feet",
    "обувь": "feet",
    "ноги": "feet",
    "ботинки": "feet",
    "тапки": "feet",
    "педали": "feet",
    "сапоги": "feet",
    "boots": "feet",
}


def unequip_slot(active_items: Any, slot: str) -> Tuple[bool, str]:
    """
    Unequips whatever is in the specified slot ('head', 'torso', 'face', 'feet') or matching item.
    """
    if not isinstance(active_items, dict):
        return False, "Неверный формат инвентаря."
    target = slot.lower().strip().replace("-", "_").replace(" ", "_")
    if target in SLOT_SYNONYMS:
        slot_key = SLOT_SYNONYMS[target]
    elif target in CLOTHING_CATALOG:
        slot_key = CLOTHING_CATALOG[target]["slot"]
        if active_items.get(f"equipped_{slot_key}") != target:
            return False, f"Предмет <b>{CLOTHING_CATALOG[target]['name']}</b> сейчас не надет."
    else:
        found_id, found_item = _find_clothing_item(slot)
        if found_id and found_item:
            slot_key = found_item["slot"]
            if active_items.get(f"equipped_{slot_key}") != found_id:
                return False, f"Предмет <b>{found_item['name']}</b> сейчас не надет."
        else:
            return False, "Неверный слот или название предмета экипировки."

    current = active_items.pop(f"equipped_{slot_key}", None)
    if current and current in CLOTHING_CATALOG:
        return True, f"Ты снял <b>{CLOTHING_CATALOG[current]['name']}</b>."
    return True, "Слот очищен."


def check_wardrobe_set_achievements(active_items: Any) -> List[Dict[str, Any]]:
    """
    Checks all active set bonuses and unlocks corresponding wardrobe achievements.
    Returns list of newly unlocked achievements.
    """
    if not isinstance(active_items, dict):
        return []
    sets = get_active_set_bonuses(active_items)
    unlocked_achievements = []
    import achievements_engine
    for s in sets:
        target_ach = SET_ACHIEVEMENT_MAP.get(s["id"])
        if target_ach:
            unlocked, ach_info = achievements_engine.check_and_unlock_achievement(active_items, target_ach)
            if unlocked and ach_info:
                unlocked_achievements.append(ach_info)
    return unlocked_achievements


# -----------------------------------------------------------------------------
def check_wardrobe_collection_achievements(active_items: Any) -> List[Dict[str, Any]]:
    """
    Checks wardrobe collection size (5+, 15+, 30+ items) and awards trophies:
    - ach_wardrobe_enthusiast (5+ items)
    - ach_wardrobe_collector (15+ items)
    - ach_fashion_demon (30+ items)
    """
    if not isinstance(active_items, dict):
        return []
    owned = get_owned_wardrobe_items(active_items)
    count = len(owned)
    unlocked_achievements = []
    import achievements_engine

    if count >= 5:
        u, ach_info = achievements_engine.check_and_unlock_achievement(active_items, "ach_wardrobe_enthusiast")
        if u and ach_info:
            unlocked_achievements.append(ach_info)
    if count >= 15:
        u, ach_info = achievements_engine.check_and_unlock_achievement(active_items, "ach_wardrobe_collector")
        if u and ach_info:
            unlocked_achievements.append(ach_info)
    if count >= 30:
        u, ach_info = achievements_engine.check_and_unlock_achievement(active_items, "ach_fashion_demon")
        if u and ach_info:
            unlocked_achievements.append(ach_info)

    return unlocked_achievements


# -----------------------------------------------------------------------------
# Wardrobe Durability & Repair System
# -----------------------------------------------------------------------------

def apply_armor_durability_hit(
    active_items: Dict[str, Any],
    slot: str = "body",
    damage_pct: float = 0.10,
    auto_unequip: bool = False
) -> Tuple[bool, str]:
    """
    Applies durability damage to the equipped item in the specified slot.
    - slot: 'body'/'torso', 'head', 'face', 'feet' (or direct item_id).
    - damage_pct: fraction or percentage of durability lost (e.g. 0.10 for 10%).
    - auto_unequip: if True, unequips the item when durability hits 0.
    If item durability reaches 0, it becomes broken and its stat defense is disabled.
    Guarantees durability never drops below 0.0 (-1, -5 clamped to 0.0).
    """
    if not isinstance(active_items, dict):
        return False, "Неверный формат инвентаря."

    item_id = None
    if slot in CLOTHING_CATALOG:
        item_id = slot
    else:
        normalized_slot = "torso" if slot == "body" else slot
        item_id = (
            active_items.get(f"equipped_{normalized_slot}")
            or active_items.get(f"equipped_{slot}")
        )
        if not item_id and slot in ("body", "torso"):
            item_id = active_items.get("equipped_torso") or active_items.get("equipped_body")

    if not item_id or item_id not in CLOTHING_CATALOG:
        return False, f"В слоте '{slot}' нет экипированного предмета."

    item_info = CLOTHING_CATALOG[item_id]
    item_name = item_info.get("name", item_id)
    dur_key = f"{item_id}_durability"
    broken_key = f"{item_id}_broken"

    # Current durability with strict non-negative clamping
    curr_dur, is_already_broken = _extract_item_durability(active_items, item_id)
    if is_already_broken:
        active_items[dur_key] = 0.0
        active_items[broken_key] = True
        if isinstance(active_items.get(item_id), dict):
            active_items[item_id]["durability"] = 0.0
            active_items[item_id]["broken"] = True
        if auto_unequip:
            unequip_slot(active_items, slot)
        return False, f"Предмет {item_name} уже сломан и требует ремонта!"

    if (
        damage_pct is None
        or isinstance(damage_pct, bool)
        or not isinstance(damage_pct, (int, float))
        or math.isnan(damage_pct)
        or math.isinf(damage_pct)
        or damage_pct <= 0.0
    ):
        if dur_key in active_items and _parse_safe_float(active_items.get(dur_key), default=-1.0) != curr_dur:
            active_items[dur_key] = curr_dur
        return True, f"Урон по прочности предмета {item_name} не нанесен."

    dmg_points = round(damage_pct * 100.0, 2) if damage_pct < 1.0 else round(damage_pct, 2)
    new_dur = max(0.0, min(100.0, round(curr_dur - dmg_points, 2)))
    active_items[dur_key] = new_dur
    if isinstance(active_items.get(item_id), dict):
        active_items[item_id]["durability"] = new_dur

    if new_dur <= 0.0:
        active_items[dur_key] = 0.0
        active_items[broken_key] = True
        if isinstance(active_items.get(item_id), dict):
            active_items[item_id]["durability"] = 0.0
            active_items[item_id]["broken"] = True
        if auto_unequip:
            unequip_slot(active_items, slot)
            active_items[f"{item_id}_unequipped_reason"] = "сломался из-за 0% прочности"
        return True, f"Предмет {item_name} сломался! Защита отключена до ремонта."

    active_items[broken_key] = False
    if isinstance(active_items.get(item_id), dict):
        active_items[item_id]["broken"] = False
    return True, f"Прочность предмета {item_name} снизилась до {new_dur:.1f}%."


def calculate_item_repair_cost(
    item_id: str,
    current_durability: float,
    user_balance: float = 0.0,
    is_fraction: bool = False,
) -> int:
    """
    Рассчитывает стоимость ремонта предмета гардероба.
    По умолчанию current_durability задается в процентах 0.0..100.0 (единый масштаб wardrobe_engine).
    Для дробной шкалы 0.0..1.0 передавайте is_fraction=True.
    Стоимость масштабируется от базовой цены предмета и недостающей прочности.
    Для состоятельных пользователей добавляется небольшой налог на ремонт
    (int(user_balance * 0.002), max 10,000 ₪), создавая активный sink валюты.
    """
    item = CLOTHING_CATALOG.get(item_id, {})
    base_price = int(item.get("price", 100))

    if current_durability is None:
        cur_dur = 1.0 if is_fraction else 100.0
    else:
        try:
            cur_dur = float(current_durability)
            if math.isnan(cur_dur) or math.isinf(cur_dur):
                cur_dur = 1.0 if is_fraction else 100.0
        except (ValueError, TypeError):
            cur_dur = 1.0 if is_fraction else 100.0

    if is_fraction:
        cur_dur = max(0.0, min(1.0, cur_dur))
        missing_ratio = max(0.0, min(1.0, 1.0 - cur_dur))
    else:
        cur_dur = max(0.0, min(100.0, cur_dur))
        missing_ratio = max(0.0, min(1.0, (100.0 - cur_dur) / 100.0))

    if missing_ratio <= 0.0001:
        return 0

    base_repair_cost = int(round(base_price * missing_ratio))
    bal = max(0.0, _parse_safe_float(user_balance, default=0.0))
    repair_tax = min(10000, int(bal * 0.002))

    total_cost = base_repair_cost + repair_tax
    return max(1, total_cost) if base_repair_cost > 0 or repair_tax > 0 else 0


def repair_wardrobe_item(
    active_items: Dict[str, Any],
    item_id: str,
    user_balance: float = 0.0
) -> Tuple[bool, str, int]:
    """
    Восстанавливает прочность предмета гардероба до 100% и возвращает (успех, сообщение, списанную стоимость).
    """
    if not isinstance(active_items, dict):
        return False, "Неверный формат инвентаря.", 0

    if item_id not in CLOTHING_CATALOG:
        return False, f"Предмет '{item_id}' не найден в каталоге гардероба.", 0

    item_info = CLOTHING_CATALOG[item_id]
    item_name = item_info.get("name", item_id)
    slot = item_info.get("slot", "")

    is_owned = (
        active_items.get(f"owned_{item_id}", False)
        or active_items.get(f"{item_id}_is_permanent", False)
        or active_items.get(f"equipped_{slot}") == item_id
        or active_items.get(f"equipped_body") == item_id
        or active_items.get(f"{item_id}_durability") is not None
        or active_items.get(f"{item_id}_expires") is not None
        or (isinstance(active_items.get(item_id), dict))
    )
    if not is_owned:
        return False, f"У тебя нет предмета {item_name} в гардеробе.", 0

    dur_key = f"{item_id}_durability"
    broken_key = f"{item_id}_broken"

    curr_dur = active_items.get(dur_key)
    if isinstance(active_items.get(item_id), dict):
        curr_dur = active_items[item_id].get("durability", curr_dur)

    is_broken = (
        bool(active_items.get(broken_key, False))
        or (isinstance(active_items.get(item_id), dict) and active_items[item_id].get("broken", False))
    )

    if curr_dur is None and not is_broken:
        curr_dur = 100.0
    elif curr_dur is not None:
        curr_dur = max(0.0, min(100.0, _parse_safe_float(curr_dur, default=100.0)))

    if curr_dur is not None and curr_dur >= 100.0 and not is_broken:
        return False, f"Предмет {item_name} полностью исправен и не требует ремонта.", 0

    raw_bal = user_balance if _parse_safe_float(user_balance, default=0.0) > 0.0 else active_items.get("balance", 0.0)
    bal = max(0.0, _parse_safe_float(raw_bal, default=0.0))
    cost = calculate_item_repair_cost(item_id, curr_dur if curr_dur is not None else 0.0, bal)

    active_items[dur_key] = 100.0
    active_items[broken_key] = False
    if isinstance(active_items.get(item_id), dict):
        active_items[item_id]["durability"] = 100.0
        active_items[item_id]["broken"] = False

    now = _resolve_now()
    _, _, _, is_active = _resolve_item_expiry_state(active_items, item_id, now)
    expired_note = ""
    if not is_active:
        expired_note = " (⚠️ Срок истёк — чтобы статы работали, продли вещь в /shop!)"

    return True, f"Предмет {item_name} успешно отремонтирован до 100% за {cost:,.0f} ₪.{expired_note}", cost


# -----------------------------------------------------------------------------
# Wardrobe & Inventory UX, Card Formatting & Anonymity Helpers
# -----------------------------------------------------------------------------

def sanitize_anon_display(user_id: Union[int, str, None]) -> str:
    """
    Guarantees raw user_id never leaks into public UI, logs, cards, or item history.
    Always converts raw user_id into cryptographic anonymous phonetic hash: 'Анон [Шолтер5]'.
    """
    if user_id is None or isinstance(user_id, bool):
        return "Анон"
    try:
        from common.anon_identity import get_anon_id
        if isinstance(user_id, int) or (isinstance(user_id, str) and (s_uid := user_id.strip()).isascii() and s_uid.isdecimal()):
            uid_int = int(user_id)
            return f"Анон [{get_anon_id(uid_int)}]"
    except Exception:
        pass
    val_str = _clean_singleline(user_id)
    if not val_str:
        return "Анон"
    if val_str.isascii() and val_str.isdecimal():
        return f"Анон [id_{hash(val_str) & 0xffff}]"
    if len(val_str) > 32:
        val_str = val_str[:31].rstrip() + "…"
    return html.escape(val_str)


def format_durability_bar(durability: Any, is_broken: bool = False, bar_len: int = 10) -> str:
    """
    Renders an intuitive visual progress bar for item durability.
    E.g.:
    - 100%: [██████████] 100%
    - 75%:  [███████░░░] 75%
    - 20%:  [██░░░░░░░░] 20% (⚠️ Износ!)
    - 0%:   [░░░░░░░░░░] 0% (💔 СЛОМАНО!)
    """
    safe_len = max(1, min(20, int(_parse_safe_float(bar_len, default=10.0))))
    dur = max(0.0, min(100.0, _parse_safe_float(durability, default=0.0 if is_broken else 100.0)))
    if _parse_safe_bool(is_broken) or dur <= 0.0:
        return f"[{'░' * safe_len}] 0.0% (💔 СЛОМАНО!)"
    filled = int(round((dur / 100.0) * safe_len))
    empty = safe_len - filled
    bar = "█" * filled + "░" * empty
    if dur <= 25.0:
        return f"[{bar}] {dur:.1f}% (⚠️ Износ!)"
    return f"[{bar}] {dur:.1f}%"


def format_toxicity_combat_effect(total_toxicity: Any, compact: bool = False) -> str:
    """
    Explains the concrete live combat effect of total_toxicity:
    - Rob deflect armor pierce: -min(20%, tox * 0.2%)
    - Mute reduction armor pierce: -min(25%, int(tox * 0.25)%)
    - Attack / debuff duration boost: +min(30%, tox * 0.3%)
    """
    tox = int(_parse_safe_float(total_toxicity, default=0.0))

    if tox < 0:
        return "мирный вайб (пробив 0%)" if compact else "мирный вайб: пробив брони 0%, бонус длительности атак 0%"
    if tox == 0:
        return "пробив 0%, +0% атак" if compact else "бонус пробива брони и до +30% к силе атак от токсичного шмота"

    tox_eff = min(200, max(0, tox))
    dur_bonus = min(30.0, round(tox_eff * 0.3, 1))
    rob_pierce = min(20.0, round(tox_eff * 0.2, 1))
    mute_pierce = min(25, int(tox_eff * 0.25))
    if compact:
        return f"пробив -{rob_pierce:g}% / -{mute_pierce}% резиста, +{dur_bonus:g}% атак"
    return (
        f"пробив брони -{rob_pierce:g}%, пробив мут-резиста -{mute_pierce}% "
        f"и +{dur_bonus:g}% к длительности атак"
    )


def _describe_missing_set_item(
    item_id: str,
    broken_ids: set,
    expired_ids: set,
    owned_ids: set,
) -> Tuple[str, str]:
    info = CLOTHING_CATALOG.get(item_id, {})
    name = info.get("name", item_id)
    if item_id in broken_ids:
        return f"почини {name} (/repair {item_id})", f"почини /repair {item_id}"
    if item_id in expired_ids:
        return f"продли {name} (/shop)", f"продли {name}"
    if item_id in owned_ids:
        return f"надень {name} (/equip {item_id})", f"надень /equip {item_id}"
    if info.get("non_buyable"):
        return f"нужно: {name} (из кейсов)", f"нужно: {name}"
    return f"нужно: {name} (/shop)", f"нужно: {name}"


def get_wardrobe_set_progress(
    active_items: Any,
    current_time: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Returns partial set progress entries (where >=1 piece of a set is actively equipped
    and functional, while the set is not yet completed).
    """
    items_dict = _safe_dict_payload(active_items)
    if not items_dict:
        return []

    now = _resolve_now(current_time)
    equipped = get_equipped_gear(items_dict, current_time=now)
    expired = get_expired_equipped_gear(items_dict, current_time=now)
    owned = get_owned_wardrobe_items(items_dict, current_time=now)

    functional_ids = {
        it["id"] for it in equipped.values()
        if it and not (it.get("is_broken") or it.get("broken"))
    }
    if not functional_ids:
        return []

    broken_ids = {
        it["id"] for it in equipped.values()
        if it and (it.get("is_broken") or it.get("broken"))
    }
    expired_ids = {it["id"] for it in expired.values() if it}
    owned_unbroken_ids = {
        it["id"] for it in owned
        if not (it.get("is_broken") or it.get("broken"))
    }

    progress: List[Dict[str, Any]] = []
    for set_id, set_info in SET_BONUSES.items():
        if set_id == "set_neo":
            cloak_ok = "body_cloak" in functional_ids
            face_ok = bool({"face_anon_mask", "face_thug_glasses"} & functional_ids)
            if cloak_ok and face_ok:
                continue
            if cloak_ok and not face_ok:
                preferred = "face_anon_mask"
                if "face_thug_glasses" in (owned_unbroken_ids | broken_ids | expired_ids) and "face_anon_mask" not in owned_unbroken_ids:
                    preferred = "face_thug_glasses"
                hint, short_hint = _describe_missing_set_item(preferred, broken_ids, expired_ids, owned_unbroken_ids)
                progress.append({
                    "id": set_id,
                    "name": set_info["name"],
                    "have": 1,
                    "total": 2,
                    "missing_ids": [preferred],
                    "short_desc": set_info.get("short_desc", ""),
                    "hint": hint,
                    "short_hint": short_hint,
                })
            elif face_ok and not cloak_ok:
                hint, short_hint = _describe_missing_set_item("body_cloak", broken_ids, expired_ids, owned_unbroken_ids)
                progress.append({
                    "id": set_id,
                    "name": set_info["name"],
                    "have": 1,
                    "total": 2,
                    "missing_ids": ["body_cloak"],
                    "short_desc": set_info.get("short_desc", ""),
                    "hint": hint,
                    "short_hint": short_hint,
                })
            continue

        req_items = set_info.get("items", [])
        present = [req for req in req_items if req in functional_ids]
        missing = [req for req in req_items if req not in functional_ids]
        if present and missing:
            hints = [_describe_missing_set_item(m, broken_ids, expired_ids, owned_unbroken_ids) for m in missing]
            progress.append({
                "id": set_id,
                "name": set_info["name"],
                "have": len(present),
                "total": len(req_items),
                "missing_ids": missing,
                "short_desc": set_info.get("short_desc", ""),
                "hint": "; ".join(h[0] for h in hints),
                "short_hint": "; ".join(h[1] for h in hints),
            })

    return progress


def _collect_wardrobe_immunities(
    stats: Dict[str, Any],
    equipped: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
    compact: bool = False,
) -> List[str]:
    imm_list: List[str] = []
    head_id = (equipped or {}).get("head", {}).get("id") if (equipped and equipped.get("head") and not equipped["head"].get("is_broken")) else None

    if stats.get("shit_immunity"):
        imm_list.append("💩 /shit" if compact else "💩 Говно (/shit)")
    if stats.get("schizo_immunity"):
        imm_list.append("🧠 шиза" if compact else "🧠 Шиза (/schizopill)")
    if stats.get("laxative_immunity"):
        if head_id == "hat_cyber_ushanka":
            imm_list.append("🚽 /curse (Ушанка)" if compact else "🚽 Слабительное (/curse — Кибер-Ушанка)")
        else:
            imm_list.append("🚽 /curse" if compact else "🚽 Слабительное (/curse)")
    if not compact and stats.get("work_fine_immunity"):
        imm_list.append("💼 Штрафы на работе")
    if not compact and stats.get("stealth_profile"):
        imm_list.append("🕶️ Стелс баланса от налётчиков")
    return imm_list


def _format_compact_combat_line(
    stats: Dict[str, Any],
    equipped: Dict[str, Optional[Dict[str, Any]]],
    ultra_compact: bool = False,
) -> str:
    tot_def = int(_parse_safe_float(stats.get("total_defense"), default=0.0))
    tot_tox = int(_parse_safe_float(stats.get("total_toxicity"), default=0.0))
    tot_san = int(_parse_safe_float(stats.get("total_sanity"), default=0.0))
    imm_parts = _collect_wardrobe_immunities(stats, equipped, compact=True)

    if tot_def == 0 and tot_tox == 0 and tot_san == 0 and not imm_parts:
        return ""

    def_sign = _format_signed_int(tot_def)
    tox_sign = _format_signed_int(tot_tox)
    san_sign = _format_signed_int(tot_san)

    if ultra_compact:
        tox_eff = min(200, max(0, tot_tox))
        dur_pct = min(30.0, round(tox_eff * 0.3, 1))
        rob_p = min(20.0, round(tox_eff * 0.2, 1))
        tox_str = f"☣️{tox_sign}(-{rob_p:g}%/+{dur_pct:g}%)" if tot_tox > 0 else f"☣️{tox_sign}"
        imm_str = f" | 🔰{','.join(imm_parts)}" if imm_parts else ""
        return f"⚔️ <b>Бой:</b> 🛡️{def_sign} | {tox_str} | 🧠{san_sign}{imm_str}"

    tox_str = f"☣️ {tox_sign} ({format_toxicity_combat_effect(tot_tox, compact=True)})" if tot_tox > 0 else f"☣️ {tox_sign}"
    imm_str = f" | 🔰 иммун: {', '.join(imm_parts)}" if imm_parts else ""
    return f"⚔️ <b>Бой:</b> 🛡️ {def_sign} | {tox_str} | 🧠 {san_sign}{imm_str}"


def format_equipment_slot_line(
    slot: str,
    item_info: Optional[Dict[str, Any]],
    active_items: Optional[Dict[str, Any]] = None,
    current_time: Optional[int] = None,
) -> str:
    """
    Formats a single equipment slot with item name, durability bar, stats, and expiration/broken status.
    """
    slot_emojis = {
        "head": "🎩",
        "torso": "🧥",
        "face": "🎭",
        "feet": "👟"
    }
    slot_names = {
        "head": "Голова",
        "torso": "Торс",
        "face": "Лицо",
        "feet": "Обувь"
    }
    emo = slot_emojis.get(slot, "🎽")
    sname = slot_names.get(slot, slot.capitalize())
    if item_info is None and active_items is not None:
        item_info = get_expired_equipped_gear(active_items, current_time=current_time).get(slot)

    if not item_info:
        empty_defaults = {
            "head": "<i>(Без убора)</i>",
            "torso": "<i>(Обычная футболка)</i>",
            "face": "<i>(Чистое лицо)</i>",
            "feet": "<i>(Босиком)</i>"
        }
        return f"• {emo} <b>{sname}:</b> {empty_defaults.get(slot, '<i>(Пусто)</i>')}"

    item_id = _clean_singleline(item_info.get("id", ""))
    item_name = html.escape(_clean_singleline(item_info.get("name", item_id)))
    durability = max(0.0, min(100.0, _parse_safe_float(item_info.get("durability"), default=100.0)))
    is_missing_ttl = bool(item_info.get("missing_ttl"))
    is_expired = bool(item_info.get("is_expired") or item_info.get("expired"))
    is_broken = bool(item_info.get("is_broken") or item_info.get("broken") or durability <= 0.0)

    stats_parts = []
    if item_info.get("defense"):
        def_val = int(_parse_safe_float(item_info["defense"], default=0.0))
        stats_parts.append(f"🛡️{'+' if def_val > 0 else ''}{def_val}")
    if item_info.get("toxicity"):
        tox_val = int(_parse_safe_float(item_info["toxicity"], default=0.0))
        stats_parts.append(f"☣️{'+' if tox_val > 0 else ''}{tox_val}")
    if item_info.get("sanity"):
        san_val = int(_parse_safe_float(item_info["sanity"], default=0.0))
        stats_parts.append(f"🧠{'+' if san_val > 0 else ''}{san_val}")
    if item_id == "hat_cyber_ushanka" or item_info.get("laxative_immunity"):
        stats_parts.append("🚽 иммун /curse")
    stats_str = f" [{', '.join(stats_parts)}]" if stats_parts else ""

    if is_missing_ttl:
        return (
            f"• {emo} <b>{sname}:</b> {item_name}{stats_str} <b>⏳ НЕТ TTL</b> — "
            f"<i>Не активировано (защита отключена)! Активируй в /shop или сними:</i> <code>/unequip {slot}</code>"
        )
    if is_expired:
        exp_label = html.escape(_clean_singleline(item_info.get("expired_label", "⌛ ПРОСРОЧЕНО")))
        return (
            f"• {emo} <b>{sname}:</b> {item_name}{stats_str} <b>{exp_label}</b> — "
            f"<i>Защита отключена! Продли в /shop или сними:</i> <code>/unequip {slot}</code>"
        )

    dur_bar = format_durability_bar(durability, is_broken=is_broken, bar_len=8)
    is_perm = bool(item_info.get("is_permanent", False))
    duration_label = html.escape(_clean_singleline(item_info.get("duration_label", "")))
    if is_perm:
        dur_label = "🌟 Навсегда"
    elif duration_label:
        dur_label = duration_label
    else:
        dur_label = "активен"

    if is_broken:
        return (
            f"• {emo} <b>{sname}:</b> {item_name}{stats_str} <b>{dur_bar}</b> — "
            f"<i>Защита отключена!</i> (💔 СЛОМАНО -> <code>/repair {html.escape(item_id)}</code>)"
        )
    return f"• {emo} <b>{sname}:</b> {item_name}{stats_str} {dur_bar} ({dur_label})"


def format_wardrobe_stats_summary(active_items: Any, current_time: Optional[int] = None) -> str:
    """
    Formats complete RPG stats with concrete combat/economy explanations:
    Defense (armor & deflection), Toxicity (armor piercing & duration boost), Sanity (resistances), Work perks.
    """
    items_dict = _safe_dict_payload(active_items) or {}
    stats = get_wardrobe_total_stats(items_dict, current_time=current_time)
    equipped = get_equipped_gear(items_dict, current_time=current_time)

    def_sign = _format_signed_int(stats.get("total_defense", 0))
    tot_tox = int(_parse_safe_float(stats.get("total_toxicity"), default=0.0))
    tox_sign = _format_signed_int(tot_tox)
    tox_desc = format_toxicity_combat_effect(tot_tox, compact=False)

    san_sign = _format_signed_int(stats.get("total_sanity", 0))

    lines = [
        "📊 <b>RPG ХАРАКТЕРИСТИКИ ЭКИПИРОВКИ:</b>",
        f"• 🛡️ <b>Броня и Защита:</b> <code>{def_sign}</code> (Рикошет грабежа: <code>{stats['rob_deflect_chance']*100:.1f}%</code>, Срез урона: <code>{stats['rob_stolen_reduction_pct']*100:.1f}%</code>)",
        f"• ☣️ <b>Токсичность:</b> <code>{tox_sign}</code> ({tox_desc})",
        f"• 🧠 <b>Рассудок:</b> <code>{san_sign}</code> (Срез дебаффов: <code>{stats['debuff_reduction_pct']*100:.1f}%</code>)"
    ]

    perks = []
    if stats.get("mute_reduction_pct", 0) > 0:
        perks.append(f"🔇 Мут-резист: <b>-{stats['mute_reduction_pct']}%</b> времени мута (/shoot и /partyvan)")
    if stats.get("evasion_chance", 0.0) > 0:
        perks.append(f"⚡ Уворот: <b>{stats['evasion_chance']*100:.0f}%</b> от /partyvan и /shoot")
    if stats.get("rob_fear_chance", 0.0) > 0:
        perks.append(f"😱 Испуг грабителя: <b>{stats['rob_fear_chance']*100:.0f}%</b> при /rob")
    if stats.get("salary_mult", 1.0) > 1.0:
        bonus_pct = int(round((stats["salary_mult"] - 1.0) * 100))
        face_eq = equipped.get("face")
        torso_eq = equipped.get("torso")
        only_intel_glasses = (
            face_eq and not face_eq.get("is_broken") and face_eq.get("id") == "face_wasserman_glasses"
            and bonus_pct == 15
            and not (torso_eq and torso_eq.get("id") == "body_wasserman")
        )
        scope_txt = "в интеллектуальных сменах /work" if only_intel_glasses else "на сменах /work"
        perks.append(f"💵 Зарплата: <b>+{bonus_pct}%</b> {scope_txt}")
    if stats.get("tips_mult", 1.0) > 1.0:
        tips_pct = int(round((stats["tips_mult"] - 1.0) * 100))
        perks.append(f"☕ Чаевые: <b>+{tips_pct}%</b> в /work")
    if stats.get("cooldown_mult", 1.0) < 1.0:
        cool_pct = int(round((1.0 - stats["cooldown_mult"]) * 100))
        perks.append(f"⏱️ Отдых: кулдаун работы сокращен на <b>{cool_pct}%</b>")
    if stats.get("casino_bonus_pct", 0) > 0:
        # Honest copy: casino_bonus_pct is cosmetic profile-card prestige only (never alters casino RTP).
        perks.append(f"🎰 Престиж-удача (/avatar): <b>+{stats['casino_bonus_pct']}%</b> (на RTP не влияет)")
    if stats.get("lootbox_flat_chance", 0.0) > 0 or stats.get("lootbox_drop_mult", 1.0) > 1.0:
        perks.append("📦 Лутбокс-магнит: повышенный шанс дропа кейсов на работе")

    imm_list = _collect_wardrobe_immunities(stats, equipped, compact=False)

    if imm_list:
        lines.append(f"• 🔰 <b>Иммунитеты:</b> {', '.join(imm_list)}")
    if perks:
        lines.append("• ⚡ <b>Пассивные перки:</b> " + "; ".join(perks))

    return "\n".join(lines)


def format_active_set_bonuses_summary(active_items: Any, current_time: Optional[int] = None) -> str:
    """
    Formats active set bonuses and partial set progress (1/2 вещей до сета ...).
    """
    sets = get_active_set_bonuses(active_items, current_time=current_time)
    progress = get_wardrobe_set_progress(active_items, current_time=current_time)
    if not sets and not progress:
        return "✨ <b>АКТИВНЫЕ СЕТЫ:</b> <i>(Нет активных сетов. Надень полный комплект одежды!)</i>"

    if sets:
        lines = ["✨ <b>АКТИВНЫЕ СЕТ-БОНУСЫ:</b>"]
        for s in sets:
            s_name = html.escape(_clean_singleline(s.get("name", "")))
            short = html.escape(_clean_singleline(s.get("short_desc") or s.get("bonus_desc", "")))
            lines.append(f"• <b>{s_name}:</b> <i>{short}</i>")
    else:
        lines = ["✨ <b>АКТИВНЫЕ СЕТЫ:</b> <i>(Нет активных сетов — собери комплект!)</i>"]

    for p in progress:
        p_name = html.escape(_clean_singleline(p.get("name", "")))
        p_hint = html.escape(_clean_singleline(p.get("hint", "")))
        lines.append(f"• 🧩 <b>{p['have']}/{p['total']} вещей до сета {p_name}:</b> <i>{p_hint}</i>")
    return "\n".join(lines)


def get_wardrobe_durability_warnings(active_items: Any, current_time: Optional[int] = None) -> List[str]:
    """
    Inspects equipped gear (active and expired) and returns actionable warnings
    for broken, low-durability, or expired equipped items.
    """
    items_dict = _safe_dict_payload(active_items) or {}
    now = _resolve_now(current_time)
    equipped = get_equipped_gear(items_dict, current_time=now)
    expired = get_expired_equipped_gear(items_dict, current_time=now)
    warnings: List[str] = []

    for slot in ("head", "torso", "face", "feet"):
        item = equipped.get(slot)
        if item:
            item_id = _clean_singleline(item["id"])
            item_name = html.escape(_clean_singleline(item.get("name", item_id)))
            safe_id = html.escape(item_id)
            dur = _parse_safe_float(item.get("durability"), default=100.0)
            def_str = _format_signed_int(item.get("defense", 0))
            is_broken = item.get("is_broken", False) or item.get("broken", False) or dur <= 0.0
            if is_broken:
                warnings.append(
                    f"💔 <b>{item_name} СЛОМАН (0% прочности)!</b> "
                    f"Защита ({def_str} Брони) отключена. Отремонтируй: <code>/repair {safe_id}</code>"
                )
            elif dur <= 25.0:
                warnings.append(
                    f"⚠️ <b>{item_name} на грани поломки ({dur:.1f}% прочности)!</b> "
                    f"Отремонтируй до боя: <code>/repair {safe_id}</code>"
                )
            continue

        exp_item = expired.get(slot)
        if exp_item:
            item_name = html.escape(_clean_singleline(exp_item.get("name", exp_item.get("id", ""))))
            def_str = _format_signed_int(exp_item.get("defense", 0))
            if exp_item.get("missing_ttl"):
                warnings.append(
                    f"⏳ <b>{item_name} без активного срока (нет TTL)!</b> "
                    f"Защита ({def_str} Брони) не действует. Активируй в /shop или сними: <code>/unequip {slot}</code>"
                )
            else:
                warnings.append(
                    f"⌛ <b>{item_name} ПРОСРОЧЕН!</b> "
                    f"Защита ({def_str} Брони) не действует. Продли в /shop или сними: <code>/unequip {slot}</code>"
                )
    return warnings


def format_wardrobe_status(active_items: Any, current_time: Optional[int] = None) -> str:
    """
    Formats complete live status of equipped slots (active, broken, expired),
    warnings, active/in-progress sets, and combat RPG stats.
    """
    items_dict = _safe_dict_payload(active_items) or {}
    now = _resolve_now(current_time)
    equipped = get_equipped_gear(items_dict, current_time=now)
    expired = get_expired_equipped_gear(items_dict, current_time=now)
    warnings = get_wardrobe_durability_warnings(items_dict, current_time=now)

    lines = ["🥋 <b>СТАТУС ЭКИПИРОВКИ:</b>"]
    for slot in ("head", "torso", "face", "feet"):
        lines.append(format_equipment_slot_line(slot, equipped.get(slot) or expired.get(slot), items_dict, current_time=now))

    if warnings:
        lines.append("")
        lines.append("⚠️ <b>ТРЕБУЕТСЯ ВНИМАНИЕ:</b>")
        for w in warnings:
            lines.append(f" • {w}")

    lines.append("")
    lines.append(format_active_set_bonuses_summary(items_dict, current_time=now))
    lines.append("")
    lines.append(format_wardrobe_stats_summary(items_dict, current_time=now))
    return "\n".join(lines)


def format_wardrobe_full_card(
    active_items: Any,
    user_id: Optional[Union[int, str]] = None,
    balance: float = 0.0,
    page: int = 1,
    page_size: int = 6,
    current_time: Optional[int] = None,
) -> str:
    """
    Generates a crystal-clear, beautifully formatted Telegram wardrobe card.
    1. Cryptographic Anonymous header (NO raw user_id leakage!)
    2. Real-time balance and equipment overview with visual durability bars & expired slot warnings
    3. Active Set Bonuses, partial set progress (1/2 вещей до сета ...), and RPG Stats breakdown
    4. Actionable breakdown alerts and repair/unequip prompts
    """
    items_dict = _safe_dict_payload(active_items) or {}
    now = _resolve_now(current_time)
    equipped = get_equipped_gear(items_dict, current_time=now)
    expired = get_expired_equipped_gear(items_dict, current_time=now)
    owned = get_owned_wardrobe_items(items_dict, current_time=now)
    active_sets = get_active_set_bonuses(items_dict, current_time=now)
    set_progress = get_wardrobe_set_progress(items_dict, current_time=now)
    warnings = get_wardrobe_durability_warnings(items_dict, current_time=now)

    anon_str = sanitize_anon_display(user_id)
    safe_balance = int(_parse_safe_float(balance, default=0.0))
    safe_page_size = max(1, int(_parse_safe_float(page_size, default=6.0)))
    total_items = len(owned)
    total_pages = max(1, (total_items + safe_page_size - 1) // safe_page_size)
    page = max(1, min(int(_parse_safe_float(page, default=1.0)), total_pages))

    lines = [
        f"🎽 <b>ПРИМЕРОЧНАЯ И ГАРДЕРОБ [{anon_str}]</b> (Стр. {page}/{total_pages})",
        f"💳 Твой баланс: <code>{safe_balance:,} ₪</code>",
        f"<code>{'—'*28}</code>",
        "🥋 <b>НАДЕТАЯ ЭКИПИРОВКА:</b>"
    ]

    for slot in ("head", "torso", "face", "feet"):
        lines.append(format_equipment_slot_line(slot, equipped.get(slot) or expired.get(slot), items_dict, current_time=now))

    if warnings:
        lines.append("")
        has_repair = any("💔" in w or "⚠️" in w for w in warnings)
        has_expired_warn = any("⌛" in w for w in warnings)
        warn_hdr = (
            "⚠️ <b>ТРЕБУЕТСЯ РЕМОНТ И ОБСЛУЖИВАНИЕ:</b>"
            if has_repair
            else ("⌛ <b>ПРОСРОЧЕННАЯ ЭКИПИРОВКА:</b>" if has_expired_warn else "⏳ <b>НЕАКТИВНЫЕ СЛОТЫ (НЕТ TTL):</b>")
        )
        lines.append(warn_hdr)
        for w in warnings:
            lines.append(f" • {w}")

    if active_sets or set_progress:
        lines.append("")
        if active_sets:
            lines.append("✨ <b>АКТИВНЫЕ СЕТ-БОНУСЫ:</b>")
            for s in active_sets:
                s_name = html.escape(_clean_singleline(s.get("name", "")))
                short = html.escape(_clean_singleline(s.get("short_desc") or s.get("bonus_desc", "")))
                lines.append(f" • <b>{s_name}:</b> <i>{short}</i>")
        if set_progress:
            if not active_sets:
                lines.append("🧩 <b>ПРОГРЕСС СЕТОВ:</b>")
            for p in set_progress:
                p_name = html.escape(_clean_singleline(p.get("name", "")))
                p_hint = html.escape(_clean_singleline(p.get("hint", "")))
                lines.append(f" • 🧩 <b>{p['have']}/{p['total']} вещей до сета {p_name}:</b> <i>{p_hint}</i>")

    lines.append("")
    lines.append(format_wardrobe_stats_summary(items_dict, current_time=now))

    lines.append(f"<code>{'—'*28}</code>")
    lines.append(f"👗 <b>КОЛЛЕКЦИЯ ВЕЩЕЙ В ШКАФУ ({total_items} шт.):</b>")

    if owned:
        start_idx = (page - 1) * safe_page_size
        end_idx = start_idx + safe_page_size
        page_items = owned[start_idx:end_idx]

        for itm in page_items:
            eq_tag = " [НАДЕТО]" if itm.get("is_equipped") else ""
            brk_tag = " [💔 СЛОМАНО]" if itm.get("is_broken") else ""
            dur_val = _parse_safe_float(itm.get("durability"), default=100.0)
            dur_pct = f"{dur_val:.0f}%" if dur_val < 100.0 else "100%"
            safe_nm = html.escape(_clean_singleline(itm.get("name", "")))
            safe_dlbl = html.escape(_clean_singleline(itm.get("duration_label", "")))
            lines.append(f"• <b>{safe_nm}</b> ({dur_pct}){eq_tag}{brk_tag} — {safe_dlbl}")
    else:
        lines.append("<i>Твой шкаф пуст! Приобретай вещи в Бутике одежды или выбивай из Лутбоксов.</i>")

    full_card = "\n".join(lines)
    if len(full_card) > 3800:
        from common.text_utils import safe_tg_caption
        full_card = safe_tg_caption(full_card, max_len=3800)
    return full_card


def format_inventory_wardrobe_section(active_items: Any, current_time: Optional[int] = None) -> str:
    """
    Renders the wardrobe & equipped gear subsection for /inventory.
    Displays slot, item name, durability bar, expired/broken warnings, combat effects, and set progress.
    """
    items_dict = _safe_dict_payload(active_items) or {}
    now = _resolve_now(current_time)
    equipped = get_equipped_gear(items_dict, current_time=now)
    expired = get_expired_equipped_gear(items_dict, current_time=now)
    lines = []
    has_any = False
    for slot in ("head", "torso", "face", "feet"):
        item = equipped.get(slot) or expired.get(slot)
        if item:
            has_any = True
            lines.append(format_equipment_slot_line(slot, item, items_dict, current_time=now))

    if not has_any:
        return "👗 <b>НАДЕТЫЙ ГАРДЕРОБ:</b> <i>(Ничего не надето. Загляни в /wardrobe)</i>"

    res = ["👗 <b>НАДЕТЫЙ ГАРДЕРОБ И СТАТЫ:</b>"] + lines

    stats = get_wardrobe_total_stats(items_dict, current_time=now)
    combat_line = _format_compact_combat_line(stats, equipped, ultra_compact=False)
    if combat_line:
        res.append(combat_line)

    active_sets = get_active_set_bonuses(items_dict, current_time=now)
    for s in active_sets:
        s_name = html.escape(_clean_singleline(s.get("name", "")))
        short = html.escape(_clean_singleline(s.get("short_desc") or s.get("bonus_desc", "")))
        res.append(f"✨ <b>Сет:</b> {s_name} — <i>{short}</i>")

    for p in get_wardrobe_set_progress(items_dict, current_time=now):
        p_name = html.escape(_clean_singleline(p.get("name", "")))
        p_hint = html.escape(_clean_singleline(p.get("hint", "")))
        res.append(f"🧩 <b>{p['have']}/{p['total']} вещей до сета {p_name}:</b> <i>{p_hint}</i>")

    has_repair_issue = any(
        it and (it.get("is_broken") or it.get("broken") or it.get("durability", 100.0) <= 25.0)
        for it in equipped.values()
    )
    if has_repair_issue:
        res.append("⚠️ <i>Внимание: часть экипировки повреждена или сломана! Почини: /repair</i>")
    if any(not it.get("missing_ttl") for it in expired.values()):
        res.append("⌛ <i>Внимание: просроченная экипировка не защищает! Продли в /shop или сними: /unequip &lt;слот&gt;</i>")
    if any(it.get("missing_ttl") for it in expired.values()):
        res.append("⏳ <i>Внимание: экипировка без срока (нет TTL) не защищает! Активируй в /shop или сними: /unequip &lt;слот&gt;</i>")
    return "\n".join(res)


def format_inventory_equipped_block(active_items: Any, current_time: Optional[int] = None) -> str:
    """
    Compact equipped-wardrobe block for main._build_inventory_content.
    Surfaces expired slots, broken slots, tactical toxicity effect, Cyber-Ushanka immunity,
    and active/partial set progress under the canonical 'НАДЕТЫЙ ГАРДЕРОБ:' header.
    """
    items_dict = _safe_dict_payload(active_items) or {}
    now = _resolve_now(current_time)
    equipped = get_equipped_gear(items_dict, current_time=now)
    expired = get_expired_equipped_gear(items_dict, current_time=now)

    slot_labels = {
        "head": "🎩 Голова",
        "torso": "🧥 Торс",
        "face": "🎭 Лицо",
        "feet": "👟 Обувь",
    }

    wardrobe_lines: List[str] = []
    for slot_key, slot_title in slot_labels.items():
        item = equipped.get(slot_key)
        if item:
            item_id = html.escape(_clean_singleline(item["id"]))
            item_name = html.escape(_clean_singleline(item["name"]))
            if item.get("is_broken") or item.get("broken"):
                wardrobe_lines.append(
                    f" • {slot_title}: {item_name} — <b>💔 СЛОМАНО -> <code>/repair {item_id}</code></b>"
                )
                continue

            dur_val = _parse_safe_float(item.get("durability"), default=100.0)
            dur_pct = f" [{dur_val:.0f}%]" if dur_val < 100.0 else ""
            is_perm = bool(item.get("is_permanent", False))
            if is_perm:
                dur_str = "🌟 Навсегда"
            else:
                dur_lbl = html.escape(_clean_singleline(item.get("duration_label", "активен")))
                dur_str = f"осталось {dur_lbl}" if dur_lbl != "активен" else "активен"
            wardrobe_lines.append(f" • {slot_title}: {item_name}{dur_pct} ({dur_str})")
            continue

        exp_item = expired.get(slot_key)
        if exp_item:
            exp_name = html.escape(_clean_singleline(exp_item["name"]))
            if exp_item.get("missing_ttl"):
                wardrobe_lines.append(
                    f" • {slot_title}: {exp_name} — <b>⏳ НЕТ TTL</b> (не активировано, <code>/unequip {slot_key}</code>)"
                )
            else:
                wardrobe_lines.append(
                    f" • {slot_title}: {exp_name} — <b>⌛ ПРОСРОЧЕНО</b> (без защиты, <code>/unequip {slot_key}</code>)"
                )

    if not wardrobe_lines:
        return ""

    out = ["👗 <b>НАДЕТЫЙ ГАРДЕРОБ:</b>"] + wardrobe_lines

    stats = get_wardrobe_total_stats(items_dict, current_time=now)
    combat_line = _format_compact_combat_line(stats, equipped, ultra_compact=False)
    if combat_line:
        out.append(f" {combat_line}")

    active_sets = get_active_set_bonuses(items_dict, current_time=now)
    for s in active_sets:
        s_name = html.escape(_clean_singleline(s.get("name", "")))
        short = html.escape(_clean_singleline(s.get("short_desc") or s.get("bonus_desc", "")))
        out.append(f" ✨ <b>Сет:</b> {s_name} — <i>{short}</i>")

    for p in get_wardrobe_set_progress(items_dict, current_time=now):
        p_name = html.escape(_clean_singleline(p.get("name", "")))
        p_hint = html.escape(_clean_singleline(p.get("hint", "")))
        out.append(f" 🧩 <b>{p['have']}/{p['total']} вещей до сета {p_name}:</b> <i>{p_hint}</i>")

    return "\n".join(out)


def format_dressing_room_text(
    user_id: Union[int, str, None],
    balance: float,
    active_items: Any,
    page: int = 1,
    page_size: int = 6,
    anon_tag: Optional[str] = None,
    current_time: Optional[int] = None,
) -> str:
    """
    Renders Telegram-ready /wardrobe dressing room caption (strictly <= 850 chars)
    with expired/broken slot badges, set progress, tactical toxicity & immunity summary,
    and paginated owned collection.
    """
    items_dict = _safe_dict_payload(active_items) or {}
    now = _resolve_now(current_time)
    equipped = get_equipped_gear(items_dict, current_time=now)
    expired = get_expired_equipped_gear(items_dict, current_time=now)
    owned = get_owned_wardrobe_items(items_dict, current_time=now)
    active_sets = get_active_set_bonuses(items_dict, current_time=now)
    set_progress = get_wardrobe_set_progress(items_dict, current_time=now)
    stats = get_wardrobe_total_stats(items_dict, current_time=now)

    safe_page_size = max(1, int(_parse_safe_float(page_size, default=6.0)))
    total_items = len(owned)
    total_pages = max(1, (total_items + safe_page_size - 1) // safe_page_size)
    page = max(1, min(int(_parse_safe_float(page, default=1.0)), total_pages))

    header_owner = f"АНОНА [{html.escape(_clean_singleline(anon_tag))}]" if anon_tag else sanitize_anon_display(user_id)
    safe_balance = int(_parse_safe_float(balance, default=0.0))

    slot_meta = (
        ("head", "🎩", "Голова", "<i>(Голова без убора)</i>"),
        ("torso", "🧥", "Торс", "<i>(Обычная футболка)</i>"),
        ("face", "👓", "Лицо / Очки", "<i>(Чистое лицо)</i>"),
        ("feet", "👟", "Обувь / Педали", "<i>(Босиком)</i>"),
    )

    def _build_slot_lines(short_tags: bool = False) -> List[str]:
        s_lines: List[str] = []
        for slot_key, emo, title, empty_txt in slot_meta:
            it = equipped.get(slot_key)
            if it:
                it_name = html.escape(_clean_singleline(it["name"]))
                it_id = html.escape(_clean_singleline(it["id"]))
                if it.get("is_broken") or it.get("broken"):
                    tag = f"💔 -> <code>/repair {it_id}</code>" if short_tags else f"<b>💔 СЛОМАНО -> <code>/repair {it_id}</code></b>"
                    s_lines.append(f"• {emo} <b>{title}:</b> {it_name} {tag}")
                else:
                    dur_v = _parse_safe_float(it.get("durability"), default=100.0)
                    dur_t = f" ({dur_v:.0f}%)" if dur_v < 100.0 else ""
                    s_lines.append(f"• {emo} <b>{title}:</b> {it_name}{dur_t}")
                continue
            exp_it = expired.get(slot_key)
            if exp_it:
                exp_name = html.escape(_clean_singleline(exp_it["name"]))
                if exp_it.get("missing_ttl"):
                    tag = f"<b>⏳ НЕТ TTL</b> (<code>/unequip {slot_key}</code>)" if short_tags else f"<b>⏳ НЕТ TTL</b> — <i>не активировано (/unequip {slot_key})</i>"
                else:
                    tag = f"<b>⌛ ПРОСРОЧЕНО</b> (<code>/unequip {slot_key}</code>)" if short_tags else f"<b>⌛ ПРОСРОЧЕНО</b> — <i>без защиты (/unequip {slot_key})</i>"
                s_lines.append(f"• {emo} <b>{title}:</b> {exp_name} {tag}")
            else:
                s_lines.append(f"• {emo} <b>{title}:</b> {empty_txt}")
        return s_lines

    def _build_collection_lines(
        with_desc: bool = True,
        compact_coll: bool = False,
        name_limit: int = 0,
    ) -> List[str]:
        c_lines = [f"<b>Твоя коллекция вещей ({total_items} шт.):</b>"]
        if not owned:
            c_lines.append("<i>Твой гардероб пуст! Приобретай вещи в Бутике или выбивай из Лутбоксов.</i>")
            return c_lines
        start_idx = (page - 1) * safe_page_size
        end_idx = start_idx + safe_page_size
        for itm in owned[start_idx:end_idx]:
            nm = _clean_singleline(itm.get("name", ""))
            if name_limit and len(nm) > name_limit:
                nm = nm[: name_limit - 1].rstrip() + "…"
            nm = html.escape(nm)
            if compact_coll:
                exp = " (∞)" if itm.get("is_permanent") else f" ({itm.get('expires_in_hours', 0)}ч)"
                brk = " [💔]" if itm.get("is_broken") else ""
            else:
                exp = " (Навсегда)" if itm.get("is_permanent") else f" (осталось {itm.get('expires_in_hours', 0)}ч)"
                brk = " [💔 СЛОМАНО]" if itm.get("is_broken") else ""
            desc_str = ""
            if with_desc:
                desc = _clean_singleline(itm.get("desc", ""))
                if len(desc) > 35:
                    desc = desc[:32] + "..."
                if desc:
                    desc_str = f" — <i>{html.escape(desc)}</i>"
            c_lines.append(f"• {nm}{brk}{exp}{desc_str}")
        return c_lines

    def _assemble(
        with_desc: bool,
        compact_coll: bool,
        ultra_compact_combat: bool,
        short_slots: bool,
        progress_limit: int,
        name_limit: int = 0,
    ) -> str:
        parts = [
            f"🎽 <b>ПРИМЕРОЧНАЯ И ГАРДЕРОБ {header_owner}</b> (Стр. {page}/{total_pages})",
            f"Твой баланс: <code>{safe_balance:,} ₪</code>\n",
            "<b>Текущая экипировка по слотам:</b>",
        ]
        parts.extend(_build_slot_lines(short_tags=short_slots))
        parts.append("")

        if active_sets:
            for s in active_sets:
                s_name = _clean_singleline(s.get("name", ""))
                raw_short = _clean_singleline(s.get("short_desc") or s.get("bonus_desc", "")[:45])
                if name_limit and len(s_name) > max(24, name_limit + 12):
                    s_name = s_name[: max(23, name_limit + 11)].rstrip() + "…"
                if name_limit and len(raw_short) > 45:
                    raw_short = raw_short[:44].rstrip() + "…"
                parts.append(f"✨ <b>АКТИВЕН СЕТ:</b> {html.escape(s_name)}\n<i>{html.escape(raw_short)}</i>")
        if set_progress and progress_limit > 0:
            for p in set_progress[:progress_limit]:
                p_name = html.escape(_clean_singleline(p.get("name", "")))
                p_hint = html.escape(_clean_singleline(p.get("short_hint", "")))
                parts.append(f"🧩 <b>{p['have']}/{p['total']} вещей до сета {p_name}:</b> <i>{p_hint}</i>")

        combat_line = _format_compact_combat_line(stats, equipped, ultra_compact=ultra_compact_combat)
        if combat_line:
            parts.append(combat_line)
        if active_sets or (set_progress and progress_limit > 0) or combat_line:
            parts.append("")

        parts.extend(_build_collection_lines(with_desc=with_desc, compact_coll=compact_coll, name_limit=name_limit))
        return "\n".join(parts)

    candidates = (
        (True, False, False, False, 2, 0),
        (False, False, False, False, 2, 0),
        (False, False, True, False, 1, 0),
        (False, True, True, True, 1, 0),
        (False, True, True, True, 1, 24),
        (False, True, True, True, 0, 20),
    )
    for with_desc, compact_coll, ultra_combat, short_slots, prog_lim, n_lim in candidates:
        text = _assemble(with_desc, compact_coll, ultra_combat, short_slots, prog_lim, n_lim)
        if len(text) <= 850:
            return text

    from common.text_utils import safe_tg_caption
    return safe_tg_caption(text, max_len=850)


def degrade_equipped_gear_on_combat(
    active_items: Dict[str, Any],
    action: str = "shoot",
    damage_pct: float = 0.05,
    auto_unequip: bool = False
) -> Tuple[bool, List[str]]:
    """
    Applies realistic wear & tear across relevant equipped armor slots during PvP combat.
    - 'rob': degrades torso armor (or fallback head/face/feet)
    - 'shoot': degrades head (helmet) and torso armor
    - 'partyvan': degrades feet (shoes) and torso
    - 'shit': degrades head and torso
    Returns (any_hit_applied, list_of_warning_messages).
    """
    if not isinstance(active_items, dict):
        return False, []

    slot_targets = {
        "rob": ["torso", "head", "feet", "face"],
        "shoot": ["head", "torso"],
        "partyvan": ["feet", "torso"],
        "shit": ["head", "torso"],
        "pepperspray": ["head", "face", "torso"],
        "curse": ["head", "torso"],
        "evade": ["feet", "torso"],
        "cloak": ["torso"],
        "boots": ["feet", "torso"],
    }.get(action, ["torso", "head"])

    alerts = []
    any_applied = False
    now = _resolve_now()

    for slot in slot_targets:
        normalized_slot = "torso" if slot == "body" else slot
        eq_id = active_items.get(f"equipped_{normalized_slot}")
        if eq_id and eq_id in CLOTHING_CATALOG:
            _, _, _, is_active = _resolve_item_expiry_state(active_items, eq_id, now)
            if not is_active:
                continue
            old_dur = _parse_safe_float(active_items.get(f"{eq_id}_durability"), default=100.0)
            ok, msg = apply_armor_durability_hit(active_items, slot=normalized_slot, damage_pct=damage_pct, auto_unequip=auto_unequip)
            if ok:
                any_applied = True
                new_dur = _parse_safe_float(active_items.get(f"{eq_id}_durability"), default=0.0)
                is_broken = bool(active_items.get(f"{eq_id}_broken", False)) or new_dur <= 0.0
                item_name = CLOTHING_CATALOG[eq_id].get("name", eq_id)
                if is_broken:
                    alerts.append(f"💔 <b>{item_name} СЛОМАЛСЯ В БОЮ!</b> Защита отключена. Почини: <code>/repair {eq_id}</code>")
                elif new_dur <= 25.0 and old_dur > 25.0:
                    alerts.append(f"⚠️ <b>{item_name} получил тяжелые повреждения ({new_dur:.1f}%)!</b> Почини: <code>/repair {eq_id}</code>")
            break

    return any_applied, alerts


def degrade_equipped_gear_on_work(
    active_items: Dict[str, Any],
    shift_risk: float = 0.03,
    damage_pct: float = 0.02
) -> Tuple[bool, List[str]]:
    """
    Applies subtle equipment wear & tear during hazardous work shifts.
    Users with work_fine_immunity (e.g. Шлем ОМОНа, Сет ОМОНа, Кибер-Костюм) are completely immune.
    """
    if not isinstance(active_items, dict):
        return False, []

    stats = get_wardrobe_total_stats(active_items)
    if stats.get("work_fine_immunity"):
        return False, []

    import random
    if random.random() >= shift_risk:
        return False, []

    candidates = []
    now = _resolve_now()
    for slot in ("feet", "torso", "head"):
        eq_id = active_items.get(f"equipped_{slot}")
        if eq_id and eq_id in CLOTHING_CATALOG:
            _, _, _, is_active = _resolve_item_expiry_state(active_items, eq_id, now)
            if is_active:
                candidates.append((slot, eq_id))

    if not candidates:
        return False, []

    slot, eq_id = random.choice(candidates)
    old_dur = _parse_safe_float(active_items.get(f"{eq_id}_durability"), default=100.0)

    ok, msg = apply_armor_durability_hit(active_items, slot=slot, damage_pct=damage_pct, auto_unequip=False)
    alerts = []
    if ok:
        new_dur = _parse_safe_float(active_items.get(f"{eq_id}_durability"), default=0.0)
        is_broken = bool(active_items.get(f"{eq_id}_broken", False)) or new_dur <= 0.0
        item_name = CLOTHING_CATALOG[eq_id].get("name", eq_id)
        if is_broken:
            alerts.append(f"💔 <b>{item_name} износился до нуля на смене!</b> Защита отключена. Почини: <code>/repair {eq_id}</code>")
        elif new_dur <= 25.0 and old_dur > 25.0:
            alerts.append(f"⚠️ <b>{item_name} сильно износился ({new_dur:.1f}%) на работе.</b> Почини через /repair!")
    return ok, alerts
