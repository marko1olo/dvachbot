# -*- coding: utf-8 -*-
"""
market_engine.py — P2P Flea Market / Bazaar (Барахолка Двача) for DvachBot.
Handles item classification, atomic item escrow from active_items, listing cancellation,
instant purchases with 5% Abu market fee, catalog browsing with pagination and price sorting,
interactive sell wizard, and seller PM notifications.
"""

import html
import json
import logging
import math
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from common.db_pool import db_transaction, get_pool
from common.season_config import is_tax_holiday_active
from common.database import (
    add_to_abu_fund,
    add_user_global_balance,
    deduct_user_global_balance,
    get_user_global_balance,
    record_user_transaction,
)
from wardrobe_engine import CLOTHING_CATALOG

logger = logging.getLogger("market_engine")

MARKET_LISTING_ANNOUNCE_COOLDOWN_SEC = 600.0
_last_market_listing_announce_ts: float = 0.0


async def maybe_announce_market_listing(
    bot: Any,
    board_id: str,
    item_name: str,
    price: float,
    stream: str = "ru",
    now_ts: Optional[float] = None,
) -> bool:
    """Emits a throttled (10m global cooldown) 1-line announcement via process_new_post."""
    global _last_market_listing_announce_ts
    if bot is None:
        return False
    clean_name = str(item_name or "").replace("\r", " ").replace("\n", " ").strip()[:80]
    if not clean_name:
        return False
    now = float(now_ts) if now_ts is not None else time.time()
    if _last_market_listing_announce_ts > 0 and (now - _last_market_listing_announce_ts) < MARKET_LISTING_ANNOUNCE_COOLDOWN_SEC:
        return False
    _last_market_listing_announce_ts = now
    try:
        from post_processor import process_new_post
        from shared_state import NewPostParams
        safe_name = html.escape(clean_name)
        text = f"🛒 На Барахолке новый лот: <b>{safe_name}</b> за <code>{float(price):,.0f} ₪</code> — /market"
        await process_new_post(NewPostParams(
            bot_instance=bot,
            board_id=board_id or "b",
            user_id=0,
            content={"type": "text", "text": text, "is_system_message": True, "archive_allowed": True},
            reply_to_post=None,
            is_shadow_muted=False,
            stream=stream,
        ))
        return True
    except Exception as e:
        logger.warning(f"[market_engine] Listing announcement failed: {e}")
        return False


class _MarketTxAbort(Exception):
    """Sentinel raised inside db_transaction to guarantee rollback on business-rule/rowcount failure."""

    def __init__(self, result: Any):
        super().__init__("market tx aborted")
        self.result = result


def _calc_market_fee(price: float) -> Tuple[float, float, bool]:
    """Returns (fee, payout, is_holiday) for a P2P market sale price."""
    if is_tax_holiday_active():
        return 0.0, round(price, 2), True
    raw_fee = price * 0.05
    fee = max(1.0, round(raw_fee, 2)) if price >= 1.0 else round(raw_fee, 2)
    if fee > price:
        fee = price
    return fee, round(price - fee, 2), False


def _is_ascii_digits(val: str) -> bool:
    return bool(val) and val.isascii() and val.isdigit()


def _safe_ts(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return 0
        return int(val)
    if isinstance(val, str):
        try:
            f = float(val.strip())
            if math.isnan(f) or math.isinf(f):
                return 0
            return int(f)
        except (ValueError, TypeError, OverflowError):
            return 0
    return 0


def _parse_extinguisher_charges(val: Any, default: int = 1) -> int:
    """Safely parses extinguisher_obep_charges without turning 0/bool/corrupt values into 1."""
    if val is None:
        return default
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return 0
        return max(0, int(val))
    if isinstance(val, str):
        try:
            f = float(val.strip())
            if math.isnan(f) or math.isinf(f):
                return 0
            return max(0, int(f))
        except (ValueError, TypeError, OverflowError):
            return 0
    return 0

market_router = Router(name="market_router")
router = market_router  # Alias for backward compatibility


async def ensure_market_schema(db: Any):
    """Initializes MarketListings table and indices idempotently under db_transaction."""
    if getattr(db, "_market_schema_ensured", False):
        return
    async with db_transaction(db):
        if getattr(db, "_market_schema_ensured", False):
            return
        await db.execute("""
            CREATE TABLE IF NOT EXISTS MarketListings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                seller_id INTEGER NOT NULL,
                seller_board_id TEXT NOT NULL DEFAULT 'b',
                item_id TEXT NOT NULL,
                item_type TEXT NOT NULL,
                item_name TEXT NOT NULL,
                item_data TEXT,
                price REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at REAL NOT NULL,
                buyer_id INTEGER,
                buyer_board_id TEXT,
                sold_at REAL,
                cancelled_at REAL
            );
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_market_status_price ON MarketListings(status, price);
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_market_status_created ON MarketListings(status, created_at);
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_market_seller_status ON MarketListings(seller_id, status);
        """)
        try:
            setattr(db, "_market_schema_ensured", True)
        except Exception:
            pass


__all__ = [
    "market_router",
    "router",
    "ensure_market_schema",
    "create_market_listing",
    "cancel_market_listing",
    "buy_market_listing",
    "expire_stale_market_listings",
    "get_market_catalog",
    "get_market_category_counts",
    "get_user_listings",
    "get_market_listing",
    "classify_item",
    "find_item_by_name_or_id",
    "parse_market_price",
    "get_suggested_market_price",
    "get_market_price_presets",
    "get_user_sellable_items_list",
    "extract_item_for_escrow",
    "restore_item_to_active_items",
    "cmd_buy_market",
    "cmd_cancel_market",
]

# -----------------------------------------------------------------------------
# Item Metacatalog & Categories
# -----------------------------------------------------------------------------

WEAPONS_CATALOG: Dict[str, Dict[str, Any]] = {
    "knife": {"id": "knife", "name": "🔪 Заточка", "gun_key": "knife_gun"},
    "knife_gun": {"id": "knife", "name": "🔪 Заточка", "gun_key": "knife_gun"},
    "pepperspray": {"id": "pepperspray", "name": "🧯 Перцовый баллончик", "gun_key": "pepperspray_gun"},
    "pepperspray_gun": {"id": "pepperspray", "name": "🧯 Перцовый баллончик", "gun_key": "pepperspray_gun"},
    "mute": {"id": "mute", "name": "🤐 Мьют-Ган", "gun_key": "mute_gun"},
    "mute_gun": {"id": "mute", "name": "🤐 Мьют-Ган", "gun_key": "mute_gun"},
    "partyvan": {"id": "partyvan", "name": "🚔 Пативэн-Ган", "gun_key": "partyvan_gun"},
    "partyvan_gun": {"id": "partyvan", "name": "🚔 Пативэн-Ган", "gun_key": "partyvan_gun"},
    "shit": {"id": "shit", "name": "🐒 Кусок говна", "gun_key": "shit_gun"},
    "shit_gun": {"id": "shit", "name": "🐒 Кусок говна", "gun_key": "shit_gun"},
    "vomit": {"id": "vomit", "name": "🤮 Блевотный баллончик", "gun_key": "vomit_gun"},
    "vomit_gun": {"id": "vomit", "name": "🤮 Блевотный баллончик", "gun_key": "vomit_gun"},
    "laxative": {"id": "laxative", "name": "🚽 Слабительное", "gun_key": "laxative_gun"},
    "laxative_gun": {"id": "laxative", "name": "🚽 Слабительное", "gun_key": "laxative_gun"},
    "schizopill": {"id": "schizopill", "name": "💊 Шизо-Таблетка", "gun_key": "schizopill_gun"},
    "schizopill_gun": {"id": "schizopill", "name": "💊 Шизо-Таблетка", "gun_key": "schizopill_gun"},
    "flag_ru": {"id": "flag_ru", "name": "🇷🇺 Флаг РФ", "gun_key": "flag_ru_gun"},
    "flag_ru_gun": {"id": "flag_ru", "name": "🇷🇺 Флаг РФ", "gun_key": "flag_ru_gun"},
    "flag_ua": {"id": "flag_ua", "name": "🇺🇦 Флаг Украины", "gun_key": "flag_ua_gun"},
    "flag_ua_gun": {"id": "flag_ua", "name": "🇺🇦 Флаг Украины", "gun_key": "flag_ua_gun"},
    "megaphone": {"id": "megaphone", "name": "📢 Мегафон", "gun_key": "megaphone_gun"},
    "megaphone_gun": {"id": "megaphone", "name": "📢 Мегафон", "gun_key": "megaphone_gun"},
    "janitor": {"id": "janitor", "name": "🧹 Метла Дворника", "gun_key": "janitor_broom"},
    "janitor_broom": {"id": "janitor", "name": "🧹 Метла Дворника", "gun_key": "janitor_broom"},
    "extinguisher_obep": {"id": "extinguisher_obep", "name": "🧯 Огнетушитель ОБЭП", "gun_key": "extinguisher_obep"},
    "extinguisher": {"id": "extinguisher_obep", "name": "🧯 Огнетушитель ОБЭП", "gun_key": "extinguisher_obep"},
}

PHARMA_CATALOG: Dict[str, Dict[str, Any]] = {
    "pills": {"id": "pills", "name": "💊 Аминазин", "desc": "Дешёвая самоочистка только себя (/cure)."},
    "pills_gun": {"id": "pills", "name": "💊 Аминазин", "desc": "Дешёвая самоочистка только себя (/cure)."},
    "shield": {"id": "shield", "name": "🔰 Зеркальный Щит", "desc": "Отражает атаки и выстрелы."},
    "shield_gun": {"id": "shield", "name": "🔰 Зеркальный Щит", "desc": "Отражает атаки и выстрелы."},
    "bribe": {"id": "bribe", "name": "📜 Взятка", "desc": "Индульгенция от пативэна и бана."},
    "tinfoil": {"id": "tinfoil", "name": "👽 Шапочка из фольги", "desc": "Защита от 5G и грабежа."},
    "tinfoil_hat": {"id": "tinfoil", "name": "👽 Шапочка из фольги", "desc": "Защита от 5G и грабежа."},
    "extinguisher_obep": {"id": "extinguisher_obep", "name": "🧯 Огнетушитель ОБЭП", "desc": "3 зар.: щит от рейда ОБЭП, спасение союзника, пена/обезоруживание врага 5 мин."},
}

LOOTBOXES_CATALOG: Dict[str, Dict[str, Any]] = {
    "lootbox_trash": {"id": "lootbox_trash", "name": "🗑️ Мусорный Лутбокс", "desc": "Бюджетный кейс со случайным лутом."},
    "trash_lootbox": {"id": "lootbox_trash", "name": "🗑️ Мусорный Лутбокс", "desc": "Бюджетный кейс со случайным лутом."},
    "lootbox_gold": {"id": "lootbox_gold", "name": "👑 Золотой Сейф", "desc": "Элитный кейс с шансом на вечный шмот."},
    "gold_safe": {"id": "lootbox_gold", "name": "👑 Золотой Сейф", "desc": "Элитный кейс с шансом на вечный шмот."},
    "lootbox_whale": {"id": "lootbox_whale", "name": "🐋 Сейф Олигарха", "desc": "Ультра-элитный кейс с мифическим дропом."},
    "whale_safe": {"id": "lootbox_whale", "name": "🐋 Сейф Олигарха", "desc": "Ультра-элитный кейс с мифическим дропом."},
}

MARKET_CATEGORIES: Dict[str, str] = {
    "weapon": "⚔️ Оружие",
    "clothing": "👗 Шмот",
    "pharma": "💊 Аптека",
    "lootbox": "📦 Лутбоксы",
}


def classify_item(item_id: str) -> Tuple[str, str, Dict[str, Any]]:
    """
    Определяет категорию (item_type), каноническое имя и метаданные предмета по его идентификатору.
    Возвращает (item_type, item_name, default_meta).
    """
    clean_id = item_id.lower().strip()

    if clean_id in CLOTHING_CATALOG:
        info = CLOTHING_CATALOG[clean_id]
        return "clothing", info["name"], {
            "tier": info.get("tier", 1),
            "slot": info.get("slot", "torso"),
            "duration_hours": info.get("duration_hours", 168),
            "defense": info.get("defense", 0),
            "toxicity": info.get("toxicity", 0),
            "sanity": info.get("sanity", 0),
        }

    if clean_id in WEAPONS_CATALOG:
        info = WEAPONS_CATALOG[clean_id]
        return "weapon", info["name"], {"canonical_id": info["id"], "gun_key": info.get("gun_key")}

    if clean_id in PHARMA_CATALOG:
        info = PHARMA_CATALOG[clean_id]
        return "pharma", info["name"], {"canonical_id": info["id"], "desc": info.get("desc", "")}

    if clean_id in LOOTBOXES_CATALOG:
        info = LOOTBOXES_CATALOG[clean_id]
        return "lootbox", info["name"], {"canonical_id": info["id"], "desc": info.get("desc", "")}

    # Попытка определить по префиксу
    if clean_id.startswith(("hat_", "body_", "face_", "feet_")):
        return "clothing", f"👗 {clean_id}", {}
    if clean_id.endswith("_gun") or clean_id.endswith("_weapon"):
        return "weapon", f"⚔️ {clean_id}", {}
    if "lootbox" in clean_id or "safe" in clean_id:
        return "lootbox", f"📦 {clean_id}", {}

    return "pharma", f"📦 {clean_id}", {}


MARKET_BASE_ITEM_PRICES: Dict[str, int] = {
    "shit": 80,
    "vomit": 90,
    "flag_ua": 120,
    "flag_ru": 120,
    "knife": 300,
    "pepperspray": 300,
    "mute": 500,
    "laxative": 500,
    "schizopill": 650,
    "janitor": 850,
    "partyvan": 1500,
    "extinguisher_obep": 1200,
    "megaphone": 400,
    "pills": 60,
    "shield": 500,
    "bribe": 450,
    "tinfoil": 450,
    "ksiva_polkovnik": 650,
    "badge_druzhinnik": 400,
    "cyberchad_amulet": 2500,
    "lootbox_trash": 150,
    "lootbox_gold": 500,
    "lootbox_whale": 50000,
}

_FALLBACK_MARKET_PRESETS: Tuple[int, ...] = (50, 100, 250, 500, 1000)


def _lookup_reference_shop_price(item_id: str) -> Optional[int]:
    """Looks up the canonical retail shop/catalog price for an item ID, or None if unknown."""
    clean_id = (item_id or "").lower().strip()
    if not clean_id:
        return None
    if clean_id in CLOTHING_CATALOG:
        raw_price = CLOTHING_CATALOG[clean_id].get("price")
        if isinstance(raw_price, (int, float)) and math.isfinite(raw_price) and raw_price > 0:
            return int(raw_price)
    canonical = None
    if clean_id in WEAPONS_CATALOG:
        canonical = WEAPONS_CATALOG[clean_id]["id"]
    elif clean_id in PHARMA_CATALOG:
        canonical = PHARMA_CATALOG[clean_id]["id"]
    elif clean_id in LOOTBOXES_CATALOG:
        canonical = LOOTBOXES_CATALOG[clean_id]["id"]
    for key in (clean_id, canonical):
        if key and key in MARKET_BASE_ITEM_PRICES:
            return int(MARKET_BASE_ITEM_PRICES[key])
    return None


def _round_to_10_min_50(value: float) -> int:
    rounded = int(round(value / 10.0) * 10)
    return max(50, rounded)


def get_suggested_market_price(item_id: str) -> int:
    """Returns suggested P2P sell price: 70% of shop/catalog price rounded to nearest 10 ₪ (min 50 ₪)."""
    ref = _lookup_reference_shop_price(item_id)
    if ref is None:
        return 100
    return _round_to_10_min_50(ref * 0.70)


def get_market_price_presets(item_id: str) -> List[int]:
    """Returns dynamic [50%, 70%, 90%] presets rounded to 10 ₪ (min 50, deduped), or legacy fallback."""
    ref = _lookup_reference_shop_price(item_id)
    if ref is None:
        return list(_FALLBACK_MARKET_PRESETS)
    presets: List[int] = []
    for pct in (0.50, 0.70, 0.90):
        val = _round_to_10_min_50(ref * pct)
        if val not in presets:
            presets.append(val)
    return presets


def parse_market_price(price_input: Any) -> Optional[float]:
    """
    Безопасно парсит цену для Барахолки:
    - Числа и строки: 500, '500', '50k', '50к', '1.5m', '1.5м', '50 000', '500 ₪', '500 руб'
    - Отклоняет: None, '', 'abc', 'nan', 'inf', '-inf', отрицательные числа, 0, < 1.0, > 100 000 000.
    Возвращает float >= 1.0 (округленный до 2 знаков) или None при некорректном вводе.
    """
    if price_input is None or isinstance(price_input, bool):
        return None

    if isinstance(price_input, (int, float)):
        if math.isnan(price_input) or math.isinf(price_input) or price_input < 1.0 or price_input > 100_000_000:
            return None
        return round(float(price_input), 2)

    if not isinstance(price_input, str):
        return None

    txt = price_input.strip().lower()
    if not txt:
        return None

    if txt in ("nan", "+nan", "-nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
        return None

    # Replace currency & common abbreviations
    txt = txt.replace("кк", "m").replace("kk", "m")
    txt = txt.replace("к", "k").replace("м", "m")
    for sfx in ["шекелей", "шекеля", "шекель", "рублей", "рубля", "руб", "р.", "р", "₪", "$"]:
        txt = txt.replace(sfx, "")

    # Remove spaces between digits and normalize comma
    txt = re.sub(r'(?<=\d)\s+(?=\d)', '', txt).replace(" ", "").replace(",", ".")
    if not txt:
        return None

    try:
        if txt.endswith("k"):
            val = float(txt[:-1]) * 1000.0
        elif txt.endswith("m"):
            val = float(txt[:-1]) * 1000000.0
        else:
            val = float(txt)

        if math.isnan(val) or math.isinf(val) or val < 1.0 or val > 100_000_000:
            return None
        return round(val, 2)
    except (ValueError, OverflowError):
        return None


def find_item_by_name_or_id(query: str) -> Optional[Tuple[str, str, str]]:
    """
    Находит (item_id, item_type, item_name) по пользовательскому вводу.
    """
    clean = query.lower().strip().replace(" ", "_")

    # Direct match in catalogs
    if clean in CLOTHING_CATALOG:
        return clean, "clothing", CLOTHING_CATALOG[clean]["name"]
    if clean in WEAPONS_CATALOG:
        return WEAPONS_CATALOG[clean]["id"], "weapon", WEAPONS_CATALOG[clean]["name"]
    if clean in PHARMA_CATALOG:
        return PHARMA_CATALOG[clean]["id"], "pharma", PHARMA_CATALOG[clean]["name"]
    if clean in LOOTBOXES_CATALOG:
        return LOOTBOXES_CATALOG[clean]["id"], "lootbox", LOOTBOXES_CATALOG[clean]["name"]

    # Avoid matching arbitrary items on empty or 1-char substrings
    if len(clean) < 2:
        return None

    # Fuzzy aliases first (exact match or alias substring for >= 2 chars)
    fuzzy_map = {
        "заточка": ("knife", "weapon", "🔪 Заточка"),
        "нож": ("knife", "weapon", "🔪 Заточка"),
        "перцовка": ("pepperspray", "weapon", "🧯 Перцовый баллончик"),
        "баллончик": ("pepperspray", "weapon", "🧯 Перцовый баллончик"),
        "мьют": ("mute", "weapon", "🤐 Мьют-Ган"),
        "мутган": ("mute", "weapon", "🤐 Мьют-Ган"),
        "пативэн": ("partyvan", "weapon", "🚔 Пативэн-Ган"),
        "говно": ("shit", "weapon", "🐒 Кусок говна"),
        "блевота": ("vomit", "weapon", "🤮 Блевотный баллончик"),
        "слабительное": ("laxative", "weapon", "🚽 Слабительное"),
        "шизо": ("schizopill", "weapon", "💊 Шизо-Таблетка"),
        "таблетки": ("pills", "pharma", "💊 Аминазин"),
        "аминазин": ("pills", "pharma", "💊 Аминазин"),
        "щит": ("shield", "pharma", "🔰 Зеркальный Щит"),
        "взятка": ("bribe", "pharma", "📜 Взятка"),
        "фольга": ("tinfoil", "pharma", "👽 Шапочка из фольги"),
        "шапочка": ("tinfoil", "pharma", "👽 Шапочка из фольги"),
        "мусор": ("lootbox_trash", "lootbox", "🗑️ Мусорный Лутбокс"),
        "трэш": ("lootbox_trash", "lootbox", "🗑️ Мусорный Лутбокс"),
        "сейф": ("lootbox_gold", "lootbox", "👑 Золотой Сейф"),
        "голд": ("lootbox_gold", "lootbox", "👑 Золотой Сейф"),
        "метла": ("janitor", "weapon", "🧹 Метла Дворника"),
        "дворник": ("janitor", "weapon", "🧹 Метла Дворника"),
        "огнетушитель": ("extinguisher_obep", "weapon", "🧯 Огнетушитель ОБЭП"),
        "обэп": ("extinguisher_obep", "weapon", "🧯 Огнетушитель ОБЭП"),
        "кит": ("lootbox_whale", "lootbox", "🐋 Сейф Олигарха"),
        "олигарх": ("lootbox_whale", "lootbox", "🐋 Сейф Олигарха"),
        "сейф олигарха": ("lootbox_whale", "lootbox", "🐋 Сейф Олигарха"),
        "whale": ("lootbox_whale", "lootbox", "🐋 Сейф Олигарха"),
    }
    clean_spaces = query.lower().strip()
    if clean_spaces in fuzzy_map:
        return fuzzy_map[clean_spaces]
    if clean in fuzzy_map:
        return fuzzy_map[clean]

    # Prefix match across catalogs before falling back to substring
    catalog_sources = (
        (WEAPONS_CATALOG, "weapon", True),
        (CLOTHING_CATALOG, "clothing", False),
        (PHARMA_CATALOG, "pharma", True),
        (LOOTBOXES_CATALOG, "lootbox", True),
    )
    for catalog, c_type, use_v_id in catalog_sources:
        for k, v in catalog.items():
            name_words = [w.strip(".,:;!?()[]{}\"'") for w in v["name"].lower().split()]
            if k.lower().startswith(clean) or any(w.startswith(clean_spaces) for w in name_words if w):
                return (v["id"] if use_v_id else k), c_type, v["name"]

    # Substring match only for sufficiently specific queries (>= 3 chars)
    if len(clean) >= 3:
        for catalog, c_type, use_v_id in catalog_sources:
            for k, v in catalog.items():
                if clean in k.lower() or clean_spaces in v["name"].lower():
                    return (v["id"] if use_v_id else k), c_type, v["name"]

        for alias in sorted(fuzzy_map.keys(), key=len, reverse=True):
            if alias in clean_spaces or alias in clean:
                return fuzzy_map[alias]

    return None


# -----------------------------------------------------------------------------
# Escrow & Active Items Helpers
# -----------------------------------------------------------------------------

async def _load_user_active_items_for_update(db, user_id: int, board_id: str) -> Dict[str, Any]:
    """
    Загружает active_items пользователя из БД для обновления под транзакцией с кросс-борд объединением.
    """
    from common.bot_helpers import _get_user_active_items
    return await _get_user_active_items(db, user_id, board_id)


async def _save_user_active_items(db, user_id: int, board_id: str, items: Dict[str, Any], sync_keys: Optional[Tuple[str, ...]] = None):
    """
    Сохраняет active_items пользователя в БД и аккуратно синхронизирует затронутые ключи
    на соседних досках (без полной перезаписи чужих бордовых флагов).
    """
    serialized = json.dumps(items, ensure_ascii=False)
    await db.execute(
        "INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items",
        (user_id, board_id, serialized)
    )
    # Safe key-level cross-board escrow sync so sibling boards keep unrelated board-local state
    async with db.execute("SELECT board_id, active_items FROM Users WHERE user_id = ? AND board_id != ?", (user_id, board_id)) as c:
        other_rows = await c.fetchall()
    if not other_rows:
        return
    if sync_keys is None:
        from common.bot_helpers import sync_cross_board_combat_state
        await sync_cross_board_combat_state(db, user_id, board_id, items)
        return
    for ob_id, ob_raw in other_rows:
        try:
            ob_data = json.loads(ob_raw) if isinstance(ob_raw, str) and ob_raw else {}
        except Exception:
            ob_data = {}
        if not isinstance(ob_data, dict):
            ob_data = {}
        changed = False
        for k in sync_keys:
            if k in items:
                if ob_data.get(k) != items[k] or k not in ob_data:
                    ob_data[k] = items[k]
                    changed = True
            elif k in ob_data:
                ob_data.pop(k, None)
                changed = True
        if changed:
            await db.execute(
                "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                (json.dumps(ob_data, ensure_ascii=False), user_id, ob_id),
            )


def extract_item_for_escrow(active_items: Dict[str, Any], item_id: str, item_type: str) -> Tuple[bool, Dict[str, Any], str]:
    """
    Извлекает (лочит) предмет из active_items пользователя.
    Возвращает (успех, item_data, текст_ошибки).
    """
    clean_id = item_id.lower().strip()
    now = int(time.time())
    item_data: Dict[str, Any] = {}

    if item_type == "clothing":
        has_owned = active_items.get(f"owned_{clean_id}") or active_items.get(clean_id)
        if not has_owned:
            return False, {}, "У вас нет этого предмета гардероба в инвентаре."

        from wardrobe_engine import is_wardrobe_item_broken, _extract_item_durability
        dur_val, is_broken = _extract_item_durability(active_items, clean_id)
        if is_broken or is_wardrobe_item_broken(active_items, clean_id):
            return False, {}, "❌ Нельзя выставить сломанную вещь на Базар — сначала почини её через /repair!"
        is_perm = bool(active_items.get(f"{clean_id}_is_permanent", False))
        exp_ts = active_items.get(f"{clean_id}_expires", None)
        if clean_id == "hat_tinfoil" and exp_ts is None:
            exp_ts = active_items.get("tinfoil_until") or active_items.get("tinfoil_hat")

        rem_sec = 0
        if is_perm:
            item_data["is_permanent"] = True
        elif exp_ts is not None and not isinstance(exp_ts, bool):
            rem_sec = max(0, int(float(exp_ts) - now))
            if rem_sec <= 0:
                active_items.pop(f"owned_{clean_id}", None)
                active_items.pop(clean_id, None)
                active_items.pop(f"{clean_id}_expires", None)
                if clean_id == "hat_tinfoil":
                    active_items.pop("tinfoil_until", None)
                    active_items.pop("tinfoil_hat", None)
                    active_items.pop("tinfoil", None)
                for slot_key in ["equipped_head", "equipped_torso", "equipped_face", "equipped_feet"]:
                    if active_items.get(slot_key) == clean_id:
                        active_items[slot_key] = None
                return False, {}, "Срок действия этого предмета уже истёк."
            item_data["remaining_seconds"] = rem_sec
            item_data["original_duration_hours"] = int(rem_sec / 3600)
            item_data["expires_at"] = exp_ts
        else:
            cat_dur = CLOTHING_CATALOG.get(clean_id, {}).get("duration_hours", 168)
            item_data["remaining_seconds"] = cat_dur * 3600
            item_data["expires_at"] = now + cat_dur * 3600

        for slot_key in ["equipped_head", "equipped_torso", "equipped_face", "equipped_feet"]:
            if active_items.get(slot_key) == clean_id:
                active_items[slot_key] = None

        active_items.pop(f"{clean_id}_is_permanent", None)
        active_items.pop(f"{clean_id}_expires", None)
        active_items.pop(f"{clean_id}_durability", None)
        active_items.pop(f"{clean_id}_broken", None)
        active_items.pop(f"{clean_id}_unequipped_reason", None)
        active_items.pop(f"owned_{clean_id}", None)
        active_items.pop(clean_id, None)
        if clean_id == "hat_tinfoil":
            active_items.pop("tinfoil_until", None)
            active_items.pop("tinfoil_hat", None)
            active_items.pop("tinfoil", None)
        item_data["durability"] = round(float(dur_val), 2)
        return True, item_data, ""

    elif item_type == "weapon":
        if clean_id in ("extinguisher_obep", "extinguisher"):
            if not active_items.get("extinguisher_obep"):
                return False, {}, "У вас нет Огнетушителя ОБЭП."
            charges = _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=1)
            if charges <= 0:
                active_items.pop("extinguisher_obep", None)
                active_items.pop("extinguisher_obep_charges", None)
                return False, {}, "❌ Твой Огнетушитель ОБЭП пуст (0 зарядов)."
            active_items.pop("extinguisher_obep_charges", None)
            active_items.pop("extinguisher_obep", None)
            item_data["canonical_id"] = "extinguisher_obep"
            item_data["charges"] = charges
            return True, item_data, ""

        gun_info = WEAPONS_CATALOG.get(clean_id, {})
        gun_key = gun_info.get("gun_key", f"{clean_id}_gun")
        raw_key = gun_info.get("id", clean_id)

        has_gun = active_items.get(gun_key) or active_items.get(raw_key) or active_items.get(clean_id)
        if not has_gun:
            return False, {}, "У вас нет этого оружия в инвентаре."

        active_items.pop(gun_key, None)
        active_items.pop(raw_key, None)
        active_items.pop(clean_id, None)
        item_data["canonical_id"] = raw_key
        return True, item_data, ""

    elif item_type == "pharma":
        if clean_id in ("extinguisher_obep", "extinguisher"):
            if not active_items.get("extinguisher_obep"):
                return False, {}, "У вас нет Огнетушителя ОБЭП."
            charges = _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=1)
            if charges <= 0:
                active_items.pop("extinguisher_obep", None)
                active_items.pop("extinguisher_obep_charges", None)
                return False, {}, "❌ Твой Огнетушитель ОБЭП пуст (0 зарядов)."
            active_items.pop("extinguisher_obep_charges", None)
            active_items.pop("extinguisher_obep", None)
            item_data["canonical_id"] = "extinguisher_obep"
            item_data["charges"] = charges
            return True, item_data, ""

        elif clean_id in ("pills", "pills_gun"):
            cnt = active_items.get("pills_count", 0)
            if cnt > 1:
                active_items["pills_count"] = cnt - 1
            elif cnt == 1:
                active_items.pop("pills_count", None)
                active_items.pop("pills", None)
                active_items.pop("pills_gun", None)
            elif active_items.get("pills") or active_items.get("pills_gun"):
                active_items.pop("pills", None)
                active_items.pop("pills_gun", None)
            else:
                return False, {}, "У вас нет таблеток Аминазина."
            item_data["count"] = 1
            return True, item_data, ""

        elif clean_id in ("shield", "shield_gun"):
            exp_ts = active_items.get("shield_until") or active_items.get("reflect_shield_until")
            if exp_ts:
                rem_sec = max(0, int(exp_ts - now))
                if rem_sec <= 0:
                    active_items.pop("shield_until", None)
                    active_items.pop("reflect_shield_until", None)
                    active_items.pop("shield_gun", None)
                    active_items.pop("shield", None)
                    return False, {}, "Срок действия щита уже истёк."
                active_items.pop("shield_until", None)
                active_items.pop("reflect_shield_until", None)
                active_items.pop("shield_gun", None)
                active_items.pop("shield", None)
                item_data["remaining_seconds"] = rem_sec
                item_data["expires_at"] = exp_ts
                return True, item_data, ""
            elif active_items.get("shield_gun") or active_items.get("shield"):
                active_items.pop("shield_gun", None)
                active_items.pop("shield", None)
                active_items.pop("shield_until", None)
                active_items.pop("reflect_shield_until", None)
                item_data["remaining_seconds"] = 86400
                item_data["expires_at"] = now + 86400
                return True, item_data, ""
            return False, {}, "У вас нет Зеркального Щита."

        elif clean_id in ("bribe", "bribe_count"):
            cnt = active_items.get("bribes_count", 0)
            if cnt > 1:
                active_items["bribes_count"] = cnt - 1
            elif cnt == 1:
                active_items.pop("bribes_count", None)
                active_items.pop("bribe", None)
            elif active_items.get("bribe"):
                active_items.pop("bribe", None)
            else:
                return False, {}, "У вас нет Взятки."
            item_data["count"] = 1
            return True, item_data, ""

        elif clean_id in ("tinfoil", "tinfoil_hat"):
            from wardrobe_engine import is_wardrobe_item_broken, get_wardrobe_item_durability
            if is_wardrobe_item_broken(active_items, "hat_tinfoil"):
                return False, {}, "❌ Нельзя выставить сломанную шапочку из фольги — сначала почини её через /repair!"
            dur_val = get_wardrobe_item_durability(active_items, "hat_tinfoil")
            exp_ts = max(
                float(active_items.get("tinfoil_until") or 0) if not isinstance(active_items.get("tinfoil_until"), bool) else 0.0,
                float(active_items.get("tinfoil_hat") or 0) if not isinstance(active_items.get("tinfoil_hat"), bool) else 0.0,
                float(active_items.get("hat_tinfoil_expires") or 0) if not isinstance(active_items.get("hat_tinfoil_expires"), bool) else 0.0,
            )
            if exp_ts > 0:
                rem_sec = max(0, int(exp_ts - now))
                if rem_sec <= 0:
                    active_items.pop("tinfoil_until", None)
                    active_items.pop("tinfoil_hat", None)
                    active_items.pop("tinfoil", None)
                    active_items.pop("owned_hat_tinfoil", None)
                    active_items.pop("hat_tinfoil_expires", None)
                    active_items.pop("hat_tinfoil_durability", None)
                    active_items.pop("hat_tinfoil_broken", None)
                    if active_items.get("equipped_head") == "hat_tinfoil":
                        active_items["equipped_head"] = None
                    return False, {}, "Срок действия шапочки из фольги истёк."
                active_items.pop("tinfoil_until", None)
                active_items.pop("tinfoil_hat", None)
                active_items.pop("tinfoil", None)
                active_items.pop("owned_hat_tinfoil", None)
                active_items.pop("hat_tinfoil_expires", None)
                active_items.pop("hat_tinfoil_is_permanent", None)
                active_items.pop("hat_tinfoil_durability", None)
                active_items.pop("hat_tinfoil_broken", None)
                if active_items.get("equipped_head") == "hat_tinfoil":
                    active_items["equipped_head"] = None
                item_data["remaining_seconds"] = rem_sec
                item_data["expires_at"] = exp_ts
                item_data["durability"] = round(float(dur_val), 2)
                return True, item_data, ""
            elif active_items.get("tinfoil") or active_items.get("owned_hat_tinfoil"):
                is_perm_tf = bool(active_items.pop("hat_tinfoil_is_permanent", False))
                active_items.pop("tinfoil", None)
                active_items.pop("tinfoil_until", None)
                active_items.pop("tinfoil_hat", None)
                active_items.pop("owned_hat_tinfoil", None)
                active_items.pop("hat_tinfoil_expires", None)
                active_items.pop("hat_tinfoil_durability", None)
                active_items.pop("hat_tinfoil_broken", None)
                if active_items.get("equipped_head") == "hat_tinfoil":
                    active_items["equipped_head"] = None
                if is_perm_tf:
                    item_data["is_permanent"] = True
                item_data["remaining_seconds"] = 21600
                item_data["expires_at"] = now + 21600
                item_data["durability"] = round(float(dur_val), 2)
                return True, item_data, ""
            return False, {}, "У вас нет Шапочки из фольги."

        if active_items.get(clean_id):
            active_items.pop(clean_id, None)
            return True, item_data, ""
        return False, {}, "У вас нет этого предмета."

    elif item_type == "lootbox":
        # Resolve all aliases and unify into canonical key to prevent dupe exploits
        if clean_id in ("lootbox_trash", "trash_lootbox"):
            canonical_key = "lootbox_trash"
            alias_keys = ["lootbox_trash", "trash_lootbox"]
        elif clean_id in ("lootbox_gold", "gold_safe"):
            canonical_key = "lootbox_gold"
            alias_keys = ["lootbox_gold", "gold_safe"]
        elif clean_id in ("lootbox_whale", "whale_safe"):
            canonical_key = "lootbox_whale"
            alias_keys = ["lootbox_whale", "whale_safe"]
        else:
            canonical_key = clean_id
            alias_keys = [clean_id]

        total_cnt = 0
        for ak in alias_keys:
            v = active_items.pop(ak, None)
            if isinstance(v, int):
                total_cnt += max(0, v)
            elif v:
                total_cnt += 1

        if total_cnt <= 0:
            return False, {}, "У вас нет этого кейса в инвентаре."

        if total_cnt > 1:
            active_items[canonical_key] = total_cnt - 1

        item_data["canonical_id"] = canonical_key
        item_data["count"] = 1
        return True, item_data, ""

    if active_items.get(clean_id):
        active_items.pop(clean_id, None)
        return True, item_data, ""

    return False, {}, "Предмет не найден в вашем инвентаре."


def restore_item_to_active_items(active_items: Dict[str, Any], item_id: str, item_type: str, item_data: Dict[str, Any], is_seller_cancel: bool = False) -> Dict[str, Any]:
    """
    Восстанавливает (или начисляет покупателю) предмет в active_items.
    Учитывает точное время истечения (expires_at), предотвращая заморозку/дюп таймеров.
    """
    clean_id = item_id.lower().strip()
    now = int(time.time())

    if item_type == "clothing":
        active_items.pop(f"{clean_id}_broken", None)
        active_items.pop(f"{clean_id}_unequipped_reason", None)
        granted = False
        if item_data.get("is_permanent"):
            active_items[f"owned_{clean_id}"] = True
            active_items[f"{clean_id}_is_permanent"] = True
            granted = True
        else:
            exp_ts = item_data.get("expires_at")
            if exp_ts is not None:
                if now < exp_ts:
                    rem_sec = max(0, exp_ts - now)
                    cur_exp = active_items.get(f"{clean_id}_expires", 0)
                    base = max(now, cur_exp)
                    active_items[f"owned_{clean_id}"] = True
                    active_items[f"{clean_id}_expires"] = base + rem_sec
                    granted = True
                else:
                    # Expired while on the market
                    pass
            else:
                rem_sec = item_data.get("remaining_seconds", 168 * 3600)
                cur_exp = active_items.get(f"{clean_id}_expires")
                if cur_exp and cur_exp > now:
                    active_items[f"{clean_id}_expires"] = cur_exp + rem_sec
                else:
                    active_items[f"{clean_id}_expires"] = now + rem_sec
                active_items[f"owned_{clean_id}"] = True
                granted = True

        if granted:
            raw_dur = item_data.get("durability")
            if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
                restored_dur = max(1.0, min(100.0, float(raw_dur)))
                cur_dur = active_items.get(f"{clean_id}_durability")
                if isinstance(cur_dur, (int, float)) and not isinstance(cur_dur, bool):
                    active_items[f"{clean_id}_durability"] = round(min(float(cur_dur), restored_dur), 2)
                else:
                    active_items[f"{clean_id}_durability"] = round(restored_dur, 2)
            if clean_id == "hat_tinfoil" and active_items.get("hat_tinfoil_expires"):
                tf_exp = active_items["hat_tinfoil_expires"]
                active_items["tinfoil_until"] = max(_safe_ts(active_items.get("tinfoil_until")), tf_exp)
                active_items["tinfoil_hat"] = max(_safe_ts(active_items.get("tinfoil_hat")), tf_exp)

    elif item_type == "weapon":
        if clean_id in ("extinguisher_obep", "extinguisher"):
            charges = _parse_extinguisher_charges(item_data.get("charges"), default=1)
            if charges > 0:
                prev_c = _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=0)
                active_items["extinguisher_obep"] = True
                active_items["extinguisher_obep_charges"] = prev_c + charges
        else:
            gun_info = WEAPONS_CATALOG.get(clean_id, {})
            gun_key = gun_info.get("gun_key", f"{clean_id}_gun")
            active_items[gun_key] = True

    elif item_type == "pharma":
        if clean_id in ("extinguisher_obep", "extinguisher"):
            charges = _parse_extinguisher_charges(item_data.get("charges"), default=1)
            if charges > 0:
                prev_c = _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=0)
                active_items["extinguisher_obep"] = True
                active_items["extinguisher_obep_charges"] = prev_c + charges
        elif clean_id in ("pills", "pills_gun"):
            active_items["pills_count"] = active_items.get("pills_count", 0) + item_data.get("count", 1)
            active_items["pills_gun"] = True
        elif clean_id in ("shield", "shield_gun"):
            exp_ts = item_data.get("expires_at")
            if exp_ts is not None:
                exp_ts_int = _safe_ts(exp_ts)
                if now < exp_ts_int:
                    cur_exp = max(_safe_ts(active_items.get("shield_until")), _safe_ts(active_items.get("reflect_shield_until")))
                    new_exp = max(cur_exp, exp_ts_int)
                    active_items["shield_until"] = new_exp
                    active_items["reflect_shield_until"] = new_exp
                    active_items["shield_gun"] = True
                    active_items["shield"] = True
            else:
                rem_sec = item_data.get("remaining_seconds", 86400)
                cur_exp = max(_safe_ts(active_items.get("shield_until")), _safe_ts(active_items.get("reflect_shield_until")))
                base = max(cur_exp, now)
                active_items["shield_until"] = base + rem_sec
                active_items["reflect_shield_until"] = base + rem_sec
                active_items["shield_gun"] = True
                active_items["shield"] = True
        elif clean_id in ("bribe", "bribe_count"):
            active_items["bribes_count"] = active_items.get("bribes_count", 0) + item_data.get("count", 1)
            active_items["bribe"] = True
        elif clean_id in ("tinfoil", "tinfoil_hat"):
            active_items.pop("hat_tinfoil_broken", None)
            exp_ts = item_data.get("expires_at")
            granted_tf = False
            if exp_ts is not None:
                exp_ts_int = _safe_ts(exp_ts)
                if now < exp_ts_int:
                    cur_exp = max(_safe_ts(active_items.get("tinfoil_until")), _safe_ts(active_items.get("tinfoil_hat")), _safe_ts(active_items.get("hat_tinfoil_expires")))
                    new_exp = max(cur_exp, exp_ts_int)
                    active_items["tinfoil_until"] = new_exp
                    active_items["tinfoil_hat"] = new_exp
                    active_items["hat_tinfoil_expires"] = new_exp
                    active_items["owned_hat_tinfoil"] = True
                    granted_tf = True
            else:
                rem_sec = item_data.get("remaining_seconds", 21600)
                cur_exp = max(_safe_ts(active_items.get("tinfoil_until")), _safe_ts(active_items.get("tinfoil_hat")), _safe_ts(active_items.get("hat_tinfoil_expires")))
                base = max(cur_exp, now)
                new_exp = base + rem_sec
                active_items["tinfoil_until"] = new_exp
                active_items["tinfoil_hat"] = new_exp
                active_items["hat_tinfoil_expires"] = new_exp
                active_items["owned_hat_tinfoil"] = True
                granted_tf = True
            if granted_tf:
                if item_data.get("is_permanent"):
                    active_items["hat_tinfoil_is_permanent"] = True
                raw_dur = item_data.get("durability")
                if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
                    restored_dur = max(1.0, min(100.0, float(raw_dur)))
                    cur_dur = active_items.get("hat_tinfoil_durability")
                    if isinstance(cur_dur, (int, float)) and not isinstance(cur_dur, bool):
                        active_items["hat_tinfoil_durability"] = round(min(float(cur_dur), restored_dur), 2)
                    else:
                        active_items["hat_tinfoil_durability"] = round(restored_dur, 2)
        else:
            active_items[clean_id] = True

    elif item_type == "lootbox":
        canonical_key = item_data.get("canonical_id", "lootbox_trash" if "trash" in clean_id else "lootbox_gold")
        curr = active_items.get(canonical_key, 0)
        if isinstance(curr, int) and not isinstance(curr, bool):
            active_items[canonical_key] = curr + item_data.get("count", 1)
        else:
            active_items[canonical_key] = 1

    else:
        active_items[clean_id] = True

    return active_items


# -----------------------------------------------------------------------------
# Core Market Business Logic & Database Functions
# -----------------------------------------------------------------------------

async def create_market_listing(
    db,
    seller_id: int,
    seller_board_id: Optional[str],
    item_id: str,
    price: float,
    custom_item_data: Optional[Dict[str, Any]] = None,
    item_type: Optional[str] = None
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    """
    Атомарно выставляет предмет на Базар:
    1. Проверяет и извлекает предмет из active_items продавца (escrow/lock).
    2. Создает запись в таблице MarketListings со статусом 'active'.
    Возвращает (success: bool, listing_dict: Optional[dict], error_msg: str).
    """
    parsed_price = parse_market_price(price)
    if parsed_price is None:
        try:
            num_val = float(price)
            if num_val < 1.0:
                return False, None, "Цена предмета на Базаре должна быть не менее 1.00 ₪."
            if num_val > 100_000_000:
                return False, None, "Максимальная цена предмета на Базаре — 100 000 000 ₪."
        except Exception:
            pass
        return False, None, "Некорректная цена. Укажите сумму от 1 до 100 000 000 ₪."
    price = parsed_price

    await ensure_market_schema(db)
    board_id = seller_board_id or "b"

    detected_type, item_name, default_meta = classify_item(item_id)
    final_type = item_type or detected_type

    async with db_transaction(db):
        active_items = await _load_user_active_items_for_update(db, seller_id, board_id)

        ok, extracted_meta, err = extract_item_for_escrow(active_items, item_id, final_type)
        if not ok:
            return False, None, err

        merged_meta = {**default_meta, **extracted_meta, **(custom_item_data or {})}

        await _save_user_active_items(db, seller_id, board_id, active_items)

        now = time.time()
        async with db.execute(
            """
            INSERT INTO MarketListings (
                seller_id, seller_board_id, item_id, item_type, item_name,
                item_data, price, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                seller_id,
                board_id,
                item_id,
                final_type,
                item_name,
                json.dumps(merged_meta, ensure_ascii=False),
                price,
                now,
            )
        ) as cursor:
            lot_id = cursor.lastrowid

        listing_record = {
            "id": lot_id,
            "seller_id": seller_id,
            "seller_board_id": board_id,
            "item_id": item_id,
            "item_type": final_type,
            "item_name": item_name,
            "item_data": merged_meta,
            "price": price,
            "status": "active",
            "created_at": now,
        }

        return True, listing_record, ""


async def cancel_market_listing(
    db,
    lot_id: int,
    user_id: int,
    board_id: Optional[str] = None
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    """
    Отменяет активный лот на Базаре и возвращает предмет продавцу в active_items.
    Возвращает (success: bool, item_dict: Optional[dict], error_msg: str).
    """
    await ensure_market_schema(db)
    b_id = board_id or "b"

    try:
        async with db_transaction(db):
            async with db.execute(
                "SELECT id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status "
                "FROM MarketListings WHERE id = ?",
                (lot_id,)
            ) as c:
                row = await c.fetchone()

            if not row:
                return False, None, "Лот не найден на Базаре."

            l_id, s_id, s_board, item_id, item_type, item_name, raw_data, price, status = row

            if s_id != user_id:
                return False, None, "Вы не являетесь владельцем этого лота."

            if status not in ("active", "expired"):
                return False, None, f"Лот уже не активен (текущий статус: {status})."

            item_data = {}
            if raw_data:
                try:
                    item_data = json.loads(raw_data)
                except Exception:
                    pass

            now = time.time()
            # Check if item expired while listed on Bazar
            is_expired = False
            if item_data.get("expires_at") and not item_data.get("is_permanent"):
                if now >= item_data["expires_at"]:
                    is_expired = True

            if is_expired:
                async with db.execute(
                    "UPDATE MarketListings SET status = 'expired', cancelled_at = ? WHERE id = ? AND status = 'active'",
                    (now, lot_id)
                ) as cur_exp:
                    if getattr(cur_exp, "rowcount", 0) != 1:
                        raise _MarketTxAbort((False, None, "Лот уже не активен."))
                item_dict = {
                    "lot_id": lot_id,
                    "item_id": item_id,
                    "item_type": item_type,
                    "item_name": item_name,
                    "item_data": item_data,
                    "price": price,
                    "expired": True,
                }
                return True, item_dict, "Срок действия предмета истёк, пока он находился на Базаре."

            # Claim status transition FIRST so rowcount != 1 aborts and rolls back cleanly
            async with db.execute(
                "UPDATE MarketListings SET status = 'cancelled', cancelled_at = ? WHERE id = ? AND status IN ('active', 'expired')",
                (now, lot_id)
            ) as cur_upd:
                if getattr(cur_upd, "rowcount", 0) != 1:
                    raise _MarketTxAbort((False, None, "Лот уже не активен."))

            active_items = await _load_user_active_items_for_update(db, user_id, s_board or b_id)
            active_items = restore_item_to_active_items(active_items, item_id, item_type, item_data, is_seller_cancel=True)
            await _save_user_active_items(db, user_id, s_board or b_id, active_items)

            item_dict = {
                "lot_id": lot_id,
                "item_id": item_id,
                "item_type": item_type,
                "item_name": item_name,
                "item_data": item_data,
                "price": price,
            }

            return True, item_dict, ""
    except _MarketTxAbort as abort:
        return abort.result


async def buy_market_listing(
    db,
    lot_id: int,
    buyer_id: int,
    buyer_board_id: Optional[str] = None
) -> Tuple[bool, int, float, float, float, Optional[Dict[str, Any]], str]:
    """
    Атомарно покупает лот на Базаре:
    1. Проверяет активность лота и невозможность покупки собственного лота.
    2. Списывает шекели с покупателя.
    3. Рассчитывает 5% налог Абу (минимальная комиссия 1 ₪ при цене >= 1 ₪).
    4. Зачисляет выплату продавцу и комиссию в Фонд Яхты Абу.
    5. Передает предмет в active_items покупателя.
    6. Записывает транзакции в леджер UserTransactions.
    Возвращает (success: bool, seller_id: int, price: float, payout: float, fee: float, item: Optional[dict], error_msg: str).
    """
    await ensure_market_schema(db)
    b_id = buyer_board_id or "b"

    try:
        async with db_transaction(db):
            async with db.execute(
                "SELECT id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status "
                "FROM MarketListings WHERE id = ?",
                (lot_id,)
            ) as c:
                row = await c.fetchone()

            if not row:
                return False, 0, 0.0, 0.0, 0.0, None, "Лот не найден на Базаре."

            l_id, seller_id, seller_board_id, item_id, item_type, item_name, raw_data, price, status = row

            if status != "active":
                return False, 0, 0.0, 0.0, 0.0, None, "Этот лот уже продан или снят с продажи."

            if seller_id == buyer_id:
                return False, 0, 0.0, 0.0, 0.0, None, "Нельзя покупать свой собственный лот, хитрец."

            item_data = {}
            if raw_data:
                try:
                    item_data = json.loads(raw_data)
                except Exception:
                    pass

            now = time.time()
            # Verify item has not expired while sitting on the shelf
            if item_data.get("expires_at") and not item_data.get("is_permanent"):
                if now >= item_data["expires_at"]:
                    await db.execute("UPDATE MarketListings SET status = 'expired' WHERE id = ? AND status = 'active'", (lot_id,))
                    return False, 0, 0.0, 0.0, 0.0, None, "Срок действия этого предмета уже истёк. Лот снят с продажи."

            # Claim status transition FIRST so rowcount != 1 aborts and rolls back ALL mutations
            async with db.execute(
                "UPDATE MarketListings SET status = 'sold', buyer_id = ?, buyer_board_id = ?, sold_at = ? WHERE id = ? AND status = 'active'",
                (buyer_id, b_id, now, lot_id)
            ) as cur_upd:
                if getattr(cur_upd, "rowcount", 0) != 1:
                    raise _MarketTxAbort((False, 0, 0.0, 0.0, 0.0, None, "Этот лот уже продан или снят с продажи."))

            price = float(price)

            ok, _ = await deduct_user_global_balance(db, buyer_id, b_id, price)
            if not ok:
                cur_bal = await get_user_global_balance(db, buyer_id)
                raise _MarketTxAbort((
                    False, 0, 0.0, 0.0, 0.0, None,
                    f"Недостаточно шекелей в кошельке (баланс: {cur_bal:,.2f} ₪, требуется: {price:,.2f} ₪). Пополни баланс или заработай на /work!"
                ))

            fee, payout, is_holiday = _calc_market_fee(price)

            await add_user_global_balance(db, seller_id, seller_board_id or "b", payout)
            if fee > 0:
                await add_to_abu_fund(db, fee, donor_id=seller_id, reason=f"Комиссия Базара: лот #{lot_id} ({item_name})")

            buyer_items = await _load_user_active_items_for_update(db, buyer_id, b_id)
            buyer_items = restore_item_to_active_items(buyer_items, item_id, item_type, item_data)
            await _save_user_active_items(db, buyer_id, b_id, buyer_items)

            await record_user_transaction(db, buyer_id, -price, "shop", f"Покупка на Базаре: {item_name} (лот #{lot_id})")
            seller_tx_note = "0% налоговые каникулы" if is_holiday else "-5% налог Абу"
            await record_user_transaction(db, seller_id, payout, "market", f"Продажа на Базаре: {item_name} (лот #{lot_id}, {seller_tx_note})")

            item_dict = {
                "lot_id": lot_id,
                "item_id": item_id,
                "item_type": item_type,
                "item_name": item_name,
                "item_data": item_data,
                "price": price,
                "fee": fee,
                "payout": payout,
            }

            return True, seller_id, price, payout, fee, item_dict, ""
    except _MarketTxAbort as abort:
        return abort.result


async def expire_stale_market_listings(
    db,
    ttl_days: float = 30.0,
    current_ts: Optional[float] = None,
    batch_size: int = 100,
) -> Dict[str, Any]:
    """
    Атомарно закрывает зависшие активные лоты старше ttl_days (opt-in/callable helper):
    - Лоты с непросроченным предметом (оружие, вечный шмот, кейсы, живые расходники)
      переводятся в статус 'expired_returned' (исключает повторный возврат/дюп через cancel_market_listing),
      а предмет атомарно возвращается в active_items продавца.
    - Лоты с уже истёкшим временным предметом (expires_at <= now, не is_permanent)
      переводятся в статус 'expired' без возврата протухшего предмета.
    - Записи из MarketListings никогда не удаляются деструктивно.
    """
    if not isinstance(ttl_days, (int, float)) or math.isnan(ttl_days) or math.isinf(ttl_days) or ttl_days <= 0:
        raise ValueError("ttl_days must be a positive finite number")

    await ensure_market_schema(db)
    now = float(current_ts) if current_ts is not None else time.time()
    cutoff = now - float(ttl_days) * 86400.0
    limit = max(1, min(int(batch_size), 500))

    processed = 0
    returned = 0
    expired_items = 0
    lot_ids: List[int] = []

    async with db_transaction(db):
        async with db.execute(
            """
            SELECT id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price
            FROM MarketListings
            WHERE status = 'active' AND created_at <= ?
            ORDER BY created_at ASC, id ASC
            LIMIT ?
            """,
            (cutoff, limit),
        ) as c:
            rows = await c.fetchall()

        for lot_id, seller_id, seller_board_id, item_id, item_type, item_name, raw_data, _price in rows:
            item_data: Dict[str, Any] = {}
            if raw_data:
                try:
                    parsed = json.loads(raw_data)
                    if isinstance(parsed, dict):
                        item_data = parsed
                except Exception:
                    item_data = {}

            exp_ts = item_data.get("expires_at")
            item_already_expired = bool(
                exp_ts is not None
                and not item_data.get("is_permanent")
                and now >= float(exp_ts)
            )
            target_status = "expired" if item_already_expired else "expired_returned"

            async with db.execute(
                "UPDATE MarketListings SET status = ?, cancelled_at = ? WHERE id = ? AND status = 'active'",
                (target_status, now, lot_id),
            ) as cur_upd:
                if getattr(cur_upd, "rowcount", 0) == 0:
                    continue

            if not item_already_expired:
                s_board = seller_board_id or "b"
                active_items = await _load_user_active_items_for_update(db, seller_id, s_board)
                active_items = restore_item_to_active_items(
                    active_items, item_id, item_type, item_data, is_seller_cancel=True
                )
                await _save_user_active_items(db, seller_id, s_board, active_items)
                returned += 1
            else:
                expired_items += 1

            processed += 1
            lot_ids.append(lot_id)

    return {
        "processed": processed,
        "returned": returned,
        "expired_items": expired_items,
        "lot_ids": lot_ids,
    }


# -----------------------------------------------------------------------------
# Catalog Querying, Pagination, Filtering & Sorting
# -----------------------------------------------------------------------------

async def get_market_catalog(
    db,
    category: Optional[str] = None,
    sort_order: str = "price_asc",
    page: int = 1,
    per_page: int = 5
) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    Возвращает страницу каталога активных лотов с фильтрацией и сортировкой:
    - category: 'weapon', 'clothing', 'pharma', 'lootbox' (или None / 'all' для всех)
    - sort_order: 'price_asc', 'price_desc', 'newest'
    - page: номер страницы (1-indexed)
    - per_page: количество лотов на странице
    Автоматически отсекает/деактивирует лоты с истекшим сроком годности.
    Возвращает (items: list[dict], total_pages: int, total_count: int).
    """
    await ensure_market_schema(db)
    now = time.time()

    # Auto-delist expired temporary lots from active view
    try:
        async with db.execute(
            "SELECT id, item_data FROM MarketListings WHERE status = 'active' AND item_data LIKE '%expires_at%'"
        ) as c:
            exp_candidates = await c.fetchall()
        expired_ids = []
        for cand_id, raw_m in exp_candidates:
            if raw_m:
                try:
                    m = json.loads(raw_m)
                    if not m.get("is_permanent") and m.get("expires_at", 0) <= now:
                        expired_ids.append(cand_id)
                except Exception:
                    pass
        if expired_ids:
            async with db_transaction(db):
                for i in range(0, len(expired_ids), 500):
                    chunk = expired_ids[i:i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    await db.execute(
                        f"UPDATE MarketListings SET status = 'expired' WHERE id IN ({placeholders}) AND status = 'active'",
                        tuple(chunk),
                    )
    except Exception as e:
        logger.warning("Failed auto-delisting expired market lots: %s", e)

    page = max(1, page)
    per_page = max(1, min(per_page, 20))
    offset = (page - 1) * per_page

    where_clauses = ["status = 'active'"]
    params: List[Any] = []

    # Map category aliases
    cat_canon = category
    if category in ("weapons", "weapon"):
        cat_canon = "weapon"
    elif category in ("clothes", "clothing", "wardrobe"):
        cat_canon = "clothing"
    elif category in ("pharma", "drugs"):
        cat_canon = "pharma"
    elif category in ("lootbox", "lootboxes", "boxes"):
        cat_canon = "lootbox"
    elif category in ("all", "none", None):
        cat_canon = None

    if cat_canon and cat_canon in MARKET_CATEGORIES:
        where_clauses.append("item_type = ?")
        params.append(cat_canon)

    where_sql = " AND ".join(where_clauses)

    if sort_order == "price_desc":
        order_sql = "price DESC, created_at DESC"
    elif sort_order == "newest":
        order_sql = "created_at DESC"
    else:  # price_asc
        order_sql = "price ASC, created_at DESC"

    async with db.execute(f"SELECT COUNT(*) FROM MarketListings WHERE {where_sql}", tuple(params)) as c:
        row = await c.fetchone()
        total_count = int(row[0]) if row and row[0] else 0

    total_pages = max(1, math.ceil(total_count / per_page)) if total_count > 0 else 1

    query = f"""
        SELECT id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at
        FROM MarketListings
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?
    """
    fetch_params = params + [per_page, offset]

    items: List[Dict[str, Any]] = []
    async with db.execute(query, tuple(fetch_params)) as c:
        rows = await c.fetchall()
        for r in rows:
            data = {}
            if r[6]:
                try:
                    data = json.loads(r[6])
                except Exception:
                    pass
            items.append({
                "id": r[0],
                "seller_id": r[1],
                "seller_board_id": r[2],
                "item_id": r[3],
                "item_type": r[4],
                "item_name": r[5],
                "item_data": data,
                "price": float(r[7]),
                "status": r[8],
                "created_at": float(r[9]),
            })

    return items, total_pages, total_count


async def get_user_listings(db, user_id: int, status: str = "active", page: Optional[int] = None, per_page: int = 5) -> Any:
    """
    Возвращает список лотов конкретного пользователя.
    Если page передан, возвращает (items, total_pages, total_count).
    Если page is None, возвращает items (для обратной совместимости).
    """
    await ensure_market_schema(db)
    if page is not None:
        async with db.execute(
            "SELECT COUNT(*) FROM MarketListings WHERE seller_id = ? AND status = ?",
            (user_id, status)
        ) as c:
            row = await c.fetchone()
            total_count = int(row[0]) if row and row[0] else 0

        p = max(1, page)
        pp = max(1, min(per_page, 20))
        total_pages = max(1, math.ceil(total_count / pp)) if total_count > 0 else 1
        offset = (p - 1) * pp

        query = """
            SELECT id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at
            FROM MarketListings
            WHERE seller_id = ? AND status = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """
        params = (user_id, status, pp, offset)
    else:
        query = """
            SELECT id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at
            FROM MarketListings
            WHERE seller_id = ? AND status = ?
            ORDER BY created_at DESC
        """
        params = (user_id, status)

    items: List[Dict[str, Any]] = []
    async with db.execute(query, params) as c:
        rows = await c.fetchall()
        for r in rows:
            data = {}
            if r[6]:
                try:
                    data = json.loads(r[6])
                except Exception:
                    pass
            items.append({
                "id": r[0],
                "seller_id": r[1],
                "seller_board_id": r[2],
                "item_id": r[3],
                "item_type": r[4],
                "item_name": r[5],
                "item_data": data,
                "price": float(r[7]),
                "status": r[8],
                "created_at": float(r[9]),
            })

    if page is not None:
        return items, total_pages, total_count
    return items


async def get_market_listing(db, lot_id: int) -> Optional[Dict[str, Any]]:
    """
    Возвращает информацию по конкретному лоту.
    """
    await ensure_market_schema(db)
    query = """
        SELECT id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at, buyer_id, sold_at
        FROM MarketListings
        WHERE id = ?
    """
    async with db.execute(query, (lot_id,)) as c:
        r = await c.fetchone()
        if not r:
            return None
        data = {}
        if r[6]:
            try:
                data = json.loads(r[6])
            except Exception:
                pass
        return {
            "id": r[0],
            "seller_id": r[1],
            "seller_board_id": r[2],
            "item_id": r[3],
            "item_type": r[4],
            "item_name": r[5],
            "item_data": data,
            "price": float(r[7]),
            "status": r[8],
            "created_at": float(r[9]),
            "buyer_id": r[10],
            "sold_at": float(r[11]) if r[11] else None,
        }


# -----------------------------------------------------------------------------
# Seller PM Notification Helper
# -----------------------------------------------------------------------------

async def notify_seller_lot_sold(
    bot,
    seller_id: int,
    item_name: str,
    price: float,
    payout: float,
    fee: float
) -> bool:
    """
    Отправляет прямое личное сообщение продавцу о продаже его лота в Telegram.
    Подавляет ошибки Telegram API (если бот заблокирован или ЛС закрыты).
    """
    if not bot or not seller_id:
        return False

    safe_item_name = html.escape(str(item_name))
    fee_line = (
        f"🎄 <b>Налог Абу (0%):</b> <code>0.00 ₪</code> (налоговые каникулы!)\n"
        if fee <= 0 and is_tax_holiday_active()
        else f"💸 <b>Налог Абу (5%):</b> <code>-{fee:,.2f} ₪</code>\n"
    )
    msg_text = (
        f"🛒 <b>ТВОЙ ЛОТ ПРОДАН НА БАЗАРЕ!</b>\n\n"
        f"📦 <b>Товар:</b> <b>{safe_item_name}</b>\n"
        f"💰 <b>Цена продажи:</b> <code>{price:,.2f} ₪</code>\n"
        f"{fee_line}"
        f"💵 <b>Зачислено на баланс:</b> <code>+{payout:,.2f} ₪</code>\n\n"
        f"<i>Шекели уже упали в твой кошелек! Можешь потратить их в /shop или положить в /bank.</i>"
    )

    try:
        await bot.send_message(chat_id=seller_id, text=msg_text, parse_mode="HTML")
        return True
    except Exception as e:
        logger.warning(f"Не удалось отправить уведомление о продаже лота продавцу {seller_id}: {e}")
        return False


# -----------------------------------------------------------------------------
# UI Builders & Keyboards
# -----------------------------------------------------------------------------

def _canonicalize_market_category(category: Optional[str]) -> Optional[str]:
    if category in ("weapons", "weapon"):
        return "weapon"
    if category in ("clothes", "clothing", "wardrobe"):
        return "clothing"
    if category in ("pharma", "drugs"):
        return "pharma"
    if category in ("lootbox", "lootboxes", "boxes"):
        return "lootbox"
    return None


async def get_market_category_counts(db, user_id: Optional[int] = None) -> Dict[str, int]:
    """Returns live active lot counts per canonical category plus total ('all') and seller's 'my_lots'."""
    await ensure_market_schema(db)
    counts: Dict[str, int] = {
        "weapon": 0,
        "clothing": 0,
        "pharma": 0,
        "lootbox": 0,
        "all": 0,
        "my_lots": 0,
    }
    try:
        async with db.execute(
            "SELECT item_type, COUNT(*) FROM MarketListings WHERE status = 'active' GROUP BY item_type"
        ) as c:
            rows = await c.fetchall()
        for row in rows:
            if not row:
                continue
            canon = _canonicalize_market_category(str(row[0] or "").lower().strip())
            cnt = int(row[1] or 0)
            if canon:
                counts[canon] += cnt
            counts["all"] += cnt
        if user_id:
            async with db.execute(
                "SELECT COUNT(*) FROM MarketListings WHERE status = 'active' AND seller_id = ?",
                (int(user_id),),
            ) as c_my:
                r_my = await c_my.fetchone()
                counts["my_lots"] = int(r_my[0] or 0) if r_my else 0
    except Exception as e:
        logger.debug("Failed loading market category counts: %s", e)
    return counts


def _format_lot_meta_badge(meta: Dict[str, Any]) -> str:
    """Compact inline badge summarizing key lot attributes in catalog views."""
    if not isinstance(meta, dict) or not meta:
        return ""
    tags: List[str] = []
    if meta.get("is_permanent"):
        tags.append("✨∞")
    elif meta.get("expires_at") and not isinstance(meta.get("expires_at"), bool):
        rem_h = max(0, int((float(_safe_ts(meta["expires_at"])) - time.time()) // 3600))
        if rem_h > 0:
            tags.append(f"⏳{rem_h}ч")
    elif meta.get("remaining_seconds"):
        rem_h = max(0, int(_safe_ts(meta["remaining_seconds"]) // 3600))
        if rem_h > 0:
            tags.append(f"⏳{rem_h}ч")
    if meta.get("charges") is not None and not isinstance(meta.get("charges"), bool):
        ch_val = _parse_extinguisher_charges(meta.get("charges"), default=0)
        if ch_val >= 1:
            tags.append(f"🔋{ch_val}з")
    dur = meta.get("durability")
    if isinstance(dur, (int, float)) and not isinstance(dur, bool) and float(dur) < 99.5:
        tags.append(f"🔧{float(dur):.0f}%")
    return f" [{' '.join(tags)}]" if tags else ""


def _format_market_hub_text(wallet_balance: float, counts: Dict[str, int]) -> str:
    total_active = int(counts.get("all", 0) or 0)
    tax_line = (
        "🎄 <b>Налог Абу:</b> 0% (налоговые каникулы!)\n\n"
        if is_tax_holiday_active()
        else "💸 <b>Налог Абу:</b> 5% с продавца при успешной сделке\n\n"
    )
    if total_active == 0:
        market_status = (
            "📭 <b>Витрина сейчас пуста</b> — будь первым, кто выставит лот!\n"
            "<i>Жми «Продать предмет» ниже — подберём цену (50% / 70% / 90% от /shop) в 1 тап.</i>\n\n"
        )
    else:
        my_lots = int(counts.get("my_lots", 0) or 0)
        my_note = f" (из них твоих: <b>{my_lots}</b>)" if my_lots > 0 else ""
        market_status = f"📦 <b>Активных лотов:</b> <b>{total_active}</b>{my_note}\n"
    return (
        "🛒 <b>P2P БАРАХОЛКА / ЧЁРНЫЙ РЫНОК ДВАЧА</b>\n\n"
        "Здесь аноны продают и покупают редкое оружие, шмот, кейсы и аптеку без посредников.\n\n"
        f"💰 <b>Твой кошелек:</b> <code>{wallet_balance:,.2f} ₪</code>\n"
        f"{market_status}"
        "🛡️ <b>Безопасность:</b> Эскроу-депонирование (предмет блокируется до покупки)\n"
        f"{tax_line}"
        "<i>Выбери категорию товаров ниже или выстави свой лот командой /sell:</i>"
    )


def build_market_main_menu_kb(
    counts: Optional[Dict[str, int]] = None,
    my_lots_count: int = 0,
) -> InlineKeyboardMarkup:
    """Генерирует клавиатуру главного меню Барахолки с живыми счётчиками категорий."""
    def _lbl(base: str, key: str) -> str:
        if counts is None:
            return base
        return f"{base} ({int(counts.get(key, 0) or 0)})"

    my_cnt = my_lots_count if my_lots_count > 0 else int((counts or {}).get("my_lots", 0) or 0)
    my_lots_label = f"📦 Мои лоты ({my_cnt})" if my_cnt > 0 else "📦 Мои лоты"
    total_active = int(counts.get("all", 0) or 0) if counts is not None else -1

    kb: List[List[InlineKeyboardButton]] = []
    if total_active == 0:
        kb.append([
            InlineKeyboardButton(text="🏷 Выставить первый лот (/sell)", callback_data="market_sell_menu"),
        ])
    kb.extend([
        [
            InlineKeyboardButton(text=_lbl("⚔️ Оружие", "weapon"), callback_data="market_cat:weapon:price_asc:1"),
            InlineKeyboardButton(text=_lbl("👗 Шмот", "clothing"), callback_data="market_cat:clothing:price_asc:1"),
        ],
        [
            InlineKeyboardButton(text=_lbl("💊 Аптека", "pharma"), callback_data="market_cat:pharma:price_asc:1"),
            InlineKeyboardButton(text=_lbl("📦 Лутбоксы", "lootbox"), callback_data="market_cat:lootbox:price_asc:1"),
        ],
        [
            InlineKeyboardButton(text=_lbl("📋 Все лоты", "all"), callback_data="market_cat:all:price_asc:1"),
        ],
        [
            InlineKeyboardButton(text=my_lots_label, callback_data="market_my_lots:1"),
            InlineKeyboardButton(text="🏷 Продать предмет (/sell)", callback_data="market_sell_menu"),
        ],
        [
            InlineKeyboardButton(text="⬅️ В Магазин (/shop)", callback_data="shop_main_hub"),
            InlineKeyboardButton(text="🏦 Банк Абу (/bank)", callback_data="bank_main_hub"),
        ],
        [
            InlineKeyboardButton(text="🏛 Аукцион (/auction)", callback_data="auc_page:1"),
            InlineKeyboardButton(text="📊 Пульс (/pulse)", callback_data="shub:menu"),
        ],
        [
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=kb)

def build_my_lots_kb(items: List[Dict[str, Any]], page: int, total_pages: int) -> InlineKeyboardMarkup:
    """Генерирует клавиатуру управления своими лотами с пагинацией."""
    kb_rows: List[List[InlineKeyboardButton]] = []
    for lot in items:
        lot_name = str(lot['item_name'])[:14]
        kb_rows.append([
            InlineKeyboardButton(
                text=f"❌ Снять #{lot['id']} ({lot_name})",
                callback_data=f"market_cancel:{lot['id']}"
            )
        ])

    nav_row: List[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"market_my_lots:{page-1}"))
    else:
        nav_row.append(InlineKeyboardButton(text="◀️", callback_data="market_noop"))

    nav_row.append(InlineKeyboardButton(text=f"Стр. {page}/{total_pages}", callback_data=f"market_my_lots:{page}"))

    if page < total_pages:
        nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"market_my_lots:{page+1}"))
    else:
        nav_row.append(InlineKeyboardButton(text="▶️", callback_data="market_noop"))

    if total_pages > 1:
        kb_rows.append(nav_row)

    kb_rows.append([
        InlineKeyboardButton(text="◀️ Назад на Базар", callback_data="market_main_hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=kb_rows)


def build_market_catalog_kb(
    category: str,
    sort_order: str,
    page: int,
    total_pages: int,
    items: List[Dict[str, Any]]
) -> InlineKeyboardMarkup:
    """Генерирует клавиатуру каталога Барахолки с пагинацией и сортировкой."""
    kb: List[List[InlineKeyboardButton]] = []

    if not items:
        kb.append([
            InlineKeyboardButton(text="🏷 Выставить свой лот (/sell)", callback_data="market_sell_menu"),
        ])
        if _canonicalize_market_category(category):
            kb.append([
                InlineKeyboardButton(text="📋 Посмотреть все лоты", callback_data="market_cat:all:price_asc:1"),
            ])
        kb.append([
            InlineKeyboardButton(text="📦 Мои лоты", callback_data="market_my_lots:1"),
            InlineKeyboardButton(text="🏬 В Магазин (/shop)", callback_data="shop_main_hub"),
        ])
        kb.append([
            InlineKeyboardButton(text="◀️ Назад в категории", callback_data="market_main_hub"),
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ])
        return InlineKeyboardMarkup(inline_keyboard=kb)

    # Кнопки каждого лота
    for item in items:
        price_str = f"{int(item['price']):,} ₪" if item['price'].is_integer() else f"{item['price']:,.2f} ₪"
        badge = _format_lot_meta_badge(item.get("item_data") or {})
        kb.append([
            InlineKeyboardButton(
                text=f"{item['item_name']}{badge} — {price_str}"[:60],
                callback_data=f"market_lot:{item['id']}:{category}:{sort_order}:{page}"
            )
        ])

    # Строка переключения сортировки
    sort_btn_asc = "🔹 🔼 Дешевле" if sort_order == "price_asc" else "🔼 Дешевле"
    sort_btn_desc = "🔹 🔽 Дороже" if sort_order == "price_desc" else "🔽 Дороже"
    sort_btn_new = "🔹 🆕 Новые" if sort_order == "newest" else "🆕 Новые"
    kb.append([
        InlineKeyboardButton(text=sort_btn_asc, callback_data=f"market_cat:{category}:price_asc:1"),
        InlineKeyboardButton(text=sort_btn_desc, callback_data=f"market_cat:{category}:price_desc:1"),
        InlineKeyboardButton(text=sort_btn_new, callback_data=f"market_cat:{category}:newest:1"),
    ])

    # Пагинация
    nav_row: List[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"market_cat:{category}:{sort_order}:{page-1}"))
    else:
        nav_row.append(InlineKeyboardButton(text="◀️", callback_data="market_noop"))

    nav_row.append(InlineKeyboardButton(text=f"Стр. {page}/{total_pages}", callback_data=f"market_cat:{category}:{sort_order}:{page}"))

    if page < total_pages:
        nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"market_cat:{category}:{sort_order}:{page+1}"))
    else:
        nav_row.append(InlineKeyboardButton(text="▶️", callback_data="market_noop"))

    kb.append(nav_row)

    # Категории и действия
    kb.append([
        InlineKeyboardButton(text="📦 Мои лоты", callback_data="market_my_lots:1"),
        InlineKeyboardButton(text="🏷 Продать (/sell)", callback_data="market_sell_menu"),
    ])
    kb.append([
        InlineKeyboardButton(text="◀️ Назад в категории", callback_data="market_main_hub"),
        InlineKeyboardButton(text="🏬 Торговый Хаб", callback_data="shop_main_hub"),
    ])
    kb.append([
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])

    return InlineKeyboardMarkup(inline_keyboard=kb)


async def _render_market_view(
    target: types.Message | types.CallbackQuery,
    text: str,
    kb: InlineKeyboardMarkup,
    category: str = "shop",
    prefer_banner: bool = True
):
    """Универсально отображает или обновляет представление Базара."""
    from common.bot_helpers import render_menu_transition
    await render_menu_transition(target, text, kb, category=category, prefer_banner=prefer_banner)


# -----------------------------------------------------------------------------
# User Sellable Items Scanner
# -----------------------------------------------------------------------------

def _is_ts_expired(val: Any, now: float) -> bool:
    if val is None or isinstance(val, bool):
        return False
    ts = _safe_ts(val)
    return ts > 0 and ts <= now


def _format_sellable_button_label(
    active_items: Dict[str, Any],
    item_id: str,
    item_type: str,
    item_name: str,
) -> str:
    clean_id = item_id.lower().strip()
    meta_tags: List[str] = []
    charge_count = 1
    if clean_id in ("extinguisher_obep", "extinguisher"):
        charge_count = max(1, _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=1))
        if charge_count > 1:
            meta_tags.append(f"🔋{charge_count}з")
    elif item_type == "lootbox":
        alias_pair = (
            ("lootbox_trash", "trash_lootbox") if clean_id == "lootbox_trash"
            else ("lootbox_gold", "gold_safe") if clean_id == "lootbox_gold"
            else ("lootbox_whale", "whale_safe") if clean_id == "lootbox_whale"
            else (clean_id,)
        )
        cnt = sum(
            int(v) if isinstance(v, int) and not isinstance(v, bool) else (1 if v else 0)
            for v in (active_items.get(ak) for ak in alias_pair)
        )
        if cnt > 1:
            meta_tags.append(f"x{cnt}")
    elif clean_id == "pills":
        cnt = active_items.get("pills_count", 0)
        if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt > 1:
            meta_tags.append(f"x{cnt}")
    elif clean_id == "bribe":
        cnt = active_items.get("bribes_count", 0)
        if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt > 1:
            meta_tags.append(f"x{cnt}")
    elif item_type == "clothing":
        if active_items.get(f"{clean_id}_is_permanent"):
            meta_tags.append("✨∞")
        dur_raw = active_items.get(f"{clean_id}_durability")
        if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and float(dur_raw) < 99.5:
            meta_tags.append(f"🔧{float(dur_raw):.0f}%")

    base_ref = _lookup_reference_shop_price(clean_id)
    if base_ref is not None:
        suggested = _round_to_10_min_50(base_ref * charge_count * 0.70)
        price_hint = f" ~{suggested:,}₪".replace(",", " ")
    else:
        price_hint = ""
    meta_str = f" ({' '.join(meta_tags)})" if meta_tags else ""
    return f"🏷 {item_name}{meta_str}{price_hint}"[:60]


def get_user_sellable_items_list(active_items: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    """
    Сканирует active_items пользователя и возвращает список доступных для продажи предметов:
    [(item_id, item_type, item_name), ...]
    Сразу отсеивает пустые огнетушители, сломанный и просроченный шмот/расходники.
    """
    from wardrobe_engine import is_wardrobe_item_broken

    found: List[Tuple[str, str, str]] = []
    seen = set()
    now = time.time()

    # 1. Weapons
    for key, info in WEAPONS_CATALOG.items():
        cid = info["id"]
        if cid in seen:
            continue
        if cid == "extinguisher_obep":
            if active_items.get("extinguisher_obep") and _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=1) > 0:
                found.append((cid, "weapon", info["name"]))
                seen.add(cid)
            continue
        gkey = info.get("gun_key", f"{cid}_gun")
        if active_items.get(gkey) or active_items.get(cid):
            found.append((cid, "weapon", info["name"]))
            seen.add(cid)

    # 2. Wardrobe / Clothes (skip broken & expired so users don't hit dead errors after picking a price)
    for key, info in CLOTHING_CATALOG.items():
        if key in seen:
            continue
        if active_items.get(f"owned_{key}") or active_items.get(key):
            if is_wardrobe_item_broken(active_items, key):
                continue
            is_perm = bool(active_items.get(f"{key}_is_permanent", False))
            exp_ts = active_items.get(f"{key}_expires")
            if key == "hat_tinfoil" and exp_ts is None:
                exp_ts = active_items.get("tinfoil_until") or active_items.get("tinfoil_hat")
            if not is_perm and _is_ts_expired(exp_ts, now):
                continue
            found.append((key, "clothing", info["name"]))
            seen.add(key)

    # 3. Pharma
    for key, info in PHARMA_CATALOG.items():
        cid = info["id"]
        if cid in seen:
            continue
        if cid == "pills" and (active_items.get("pills_count", 0) > 0 or active_items.get("pills") or active_items.get("pills_gun")):
            found.append(("pills", "pharma", info["name"]))
            seen.add(cid)
        elif cid == "shield" and (active_items.get("shield_until") or active_items.get("reflect_shield_until") or active_items.get("shield") or active_items.get("shield_gun")):
            sh_exp = active_items.get("shield_until") or active_items.get("reflect_shield_until")
            if _is_ts_expired(sh_exp, now):
                continue
            found.append(("shield", "pharma", info["name"]))
            seen.add(cid)
        elif cid == "bribe" and (active_items.get("bribes_count", 0) > 0 or active_items.get("bribe")):
            found.append(("bribe", "pharma", info["name"]))
            seen.add(cid)
        elif cid == "tinfoil" and "hat_tinfoil" not in seen and (active_items.get("tinfoil_until") or active_items.get("tinfoil_hat") or active_items.get("tinfoil")):
            if is_wardrobe_item_broken(active_items, "hat_tinfoil"):
                continue
            tf_exp = max(
                _safe_ts(active_items.get("tinfoil_until")),
                _safe_ts(active_items.get("tinfoil_hat")),
                _safe_ts(active_items.get("hat_tinfoil_expires")),
            )
            if not active_items.get("hat_tinfoil_is_permanent") and tf_exp > 0 and tf_exp <= now:
                continue
            found.append(("tinfoil", "pharma", info["name"]))
            seen.add(cid)

    # 4. Lootboxes
    for key, info in LOOTBOXES_CATALOG.items():
        cid = info["id"]
        if cid in seen:
            continue
        if active_items.get(cid, 0) or active_items.get(key, 0):
            found.append((cid, "lootbox", info["name"]))
            seen.add(cid)

    # 5. Elite Relics & Special Gear
    if active_items.get("extinguisher_obep") and "extinguisher_obep" not in seen:
        if _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=1) > 0:
            found.append(("extinguisher_obep", "weapon", "🧯 Огнетушитель ОБЭП"))
            seen.add("extinguisher_obep")
    if (active_items.get("lootbox_whale", 0) or active_items.get("whale_safe", 0)) and "lootbox_whale" not in seen:
        found.append(("lootbox_whale", "lootbox", "🐋 Сейф Олигарха"))
        seen.add("lootbox_whale")

    return found


# -----------------------------------------------------------------------------
# Telegram Command Handlers
# -----------------------------------------------------------------------------

@market_router.message(Command("market", "bazar", "рынок", "базар", "барахолка", "market_catalog", ignore_case=True, ignore_mention=True))
async def cmd_market(message: types.Message, board_id: str | None = None, stream: str = 'ru') -> None:
    """Главный экран каталога Барахолки с поддержкой быстрого перехода по категориям и страницам."""
    user_id = message.from_user.id if message.from_user else message.chat.id
    db = await get_pool()
    wallet_balance = await get_user_global_balance(db, user_id)

    raw_args = (message.text or "").split()[1:]
    category = None
    page = 1
    if raw_args:
        first = raw_args[0].lower().strip()
        if _is_ascii_digits(first):
            page = int(first)
            category = "all"
        elif first in ("all", "все", "всё"):
            category = "all"
            if len(raw_args) > 1 and _is_ascii_digits(raw_args[1]):
                page = int(raw_args[1])
        elif first in ("weapon", "weapons", "оружие", "пушки"):
            category = "weapon"
            if len(raw_args) > 1 and _is_ascii_digits(raw_args[1]):
                page = int(raw_args[1])
        elif first in ("clothing", "clothes", "шмот", "одежда", "гардероб"):
            category = "clothing"
            if len(raw_args) > 1 and _is_ascii_digits(raw_args[1]):
                page = int(raw_args[1])
        elif first in ("pharma", "drugs", "аптека", "фарма"):
            category = "pharma"
            if len(raw_args) > 1 and _is_ascii_digits(raw_args[1]):
                page = int(raw_args[1])
        elif first in ("lootbox", "lootboxes", "boxes", "кейсы", "боксы", "лутбоксы"):
            category = "lootbox"
            if len(raw_args) > 1 and _is_ascii_digits(raw_args[1]):
                page = int(raw_args[1])
        elif first in ("my", "мои", "mylots", "мои_лоты"):
            return await cmd_my_lots(message, board_id=board_id)

    if category:
        cat_filter = None if category == "all" else category
        items, total_pages, total_count = await get_market_catalog(db, category=cat_filter, sort_order="price_asc", page=page, per_page=5)
        cat_name = MARKET_CATEGORIES.get(category, "Все лоты")
        lines = [
            f"🛒 <b>КАТАЛОГ БАРАХОЛКИ — {cat_name}</b>",
            f"Сортировка: <b>По цене</b> | Лотов: <b>{total_count}</b> (Стр. {page}/{total_pages})",
            "<code>────────────────────────</code>",
        ]
        if not items:
            lines.append("\n📭 <b>На рынке пока нет товаров. Будь первым, кто выставит лот!</b>")
            lines.append("<i>Жми «Выставить свой лот» ниже — или сразу <code>/sell &lt;предмет&gt; &lt;цена&gt;</code></i>")
        else:
            for it in items:
                p_str = f"{int(it['price']):,} ₪" if it['price'].is_integer() else f"{it['price']:,.2f} ₪"
                badge = _format_lot_meta_badge(it.get("item_data") or {})
                is_own = " <i>(твой лот)</i>" if it["seller_id"] == user_id else ""
                lines.append(f"• <b>{html.escape(str(it['item_name']))}</b>{badge} — <code>{p_str}</code>{is_own}")
        text = "\n".join(lines)
        kb = build_market_catalog_kb(category, "price_asc", page, total_pages, items)
        await _render_market_view(message, text, kb, category="market")
        return

    counts = await get_market_category_counts(db, user_id=user_id)
    text = _format_market_hub_text(wallet_balance, counts)
    kb = build_market_main_menu_kb(counts=counts)
    await _render_market_view(message, text, kb, category="market")


@market_router.message(Command("sell", "продать", "лот", "выставить", "sell_market", "market_sell", "продать_рынок", ignore_case=True, ignore_mention=True))
async def cmd_sell(message: types.Message, board_id: str | None = None, stream: str = 'ru') -> None:
    """Команда выставления предмета на продажу или интерактивный визард."""
    b_id = board_id or "b"
    user_id = message.from_user.id if message.from_user else message.chat.id
    db = await get_pool()

    # Розыск 5★
    try:
        from common.bot_helpers import _get_user_active_items
        s_items = await _get_user_active_items(db, user_id, b_id)
        if int(s_items.get("wanted_stars", 0) or 0) >= 5:
            await message.answer(
                "🚨 <b>СЛУЖБА ФИНАНСОВОГО МОНИТОРИНГА АБУ:</b>\n"
                "Вы находитесь в федеральном розыске (5★)! Выставление лотов на Базар заблокировано полицией.\n"
                "Сбросьте розыск через взятку (<code>/bribe_cop</code>) или отсидите срок!",
                parse_mode="HTML"
            )
            return
    except Exception as e:
        logger.warning(f"Error checking wanted status in cmd_sell: {e}")

    # Мут-гард: замученным нельзя выставлять лоты
    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted
    if await check_db_shadow_muted(user_id, b_id, db=db) or await check_user_is_muted(db, user_id, b_id):
        await message.answer("🔇 Замученным нельзя торговать на базаре.")
        return

    parts = (message.text or "").split()[1:]

    # Если передан 1 аргумент (пользователь указал предмет, но забыл цену)
    if len(parts) == 1:
        resolved = find_item_by_name_or_id(parts[0])
        if resolved:
            item_id, item_type, item_name = resolved
            safe_name = html.escape(item_name)
            active_items = await _load_user_active_items_for_update(db, user_id, b_id)
            sellable_ids = {sid for sid, _, _ in get_user_sellable_items_list(active_items)}
            charge_count = 1
            if item_id in ("extinguisher_obep", "extinguisher"):
                charge_count = max(1, _parse_extinguisher_charges(active_items.get("extinguisher_obep_charges"), default=1))
            base_ref = _lookup_reference_shop_price(item_id)
            ref_price = (base_ref * charge_count) if (base_ref is not None and charge_count > 1) else base_ref
            suggested = (
                _round_to_10_min_50(ref_price * 0.70)
                if ref_price is not None
                else get_suggested_market_price(item_id)
            )
            if item_id not in sellable_ids:
                await message.answer(
                    f"⚠️ Ты указал <b>{safe_name}</b>, но сейчас его нет в доступном для продажи инвентаре (или он сломан/истёк).\n"
                    f"Открой /sell, чтобы увидеть, что можно выставить прямо сейчас, или закупись в /shop!",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="🎒 Мой инвентарь (/sell)", callback_data="market_sell_menu")],
                        [InlineKeyboardButton(text="🏬 В Магазин (/shop)", callback_data="shop_main_hub")],
                    ]),
                    parse_mode="HTML",
                )
                return
            presets = (
                list(dict.fromkeys(_round_to_10_min_50(ref_price * p) for p in (0.50, 0.70, 0.90)))
                if ref_price is not None
                else get_market_price_presets(item_id)
            )
            preset_btns = [
                InlineKeyboardButton(
                    text=(f"⭐ {pv:,} ₪" if pv == suggested else f"{pv:,} ₪").replace(",", " "),
                    callback_data=f"market_do_sell:{item_id}:{pv}",
                )
                for pv in presets[:3]
            ]
            ref_line = f"<i>Цена в /shop: ~{ref_price:,} ₪.</i>\n" if ref_price is not None else ""
            await message.answer(
                f"🏷 <b>{safe_name}</b> — жми готовую цену в 1 тап!\n"
                f"{ref_line}"
                f"Или введи свою: <code>/sell {html.escape(parts[0])} {suggested}</code>",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    preset_btns,
                    [InlineKeyboardButton(text="🎒 Все предметы", callback_data="market_sell_menu")],
                ]),
                parse_mode="HTML",
            )
            return

    # Если переданы аргументы: /sell <предмет> <цена>
    if len(parts) >= 2:
        raw_price = parts[-1]
        raw_item = " ".join(parts[:-1])

        price = parse_market_price(raw_price)
        if price is None:
            await message.answer(
                "❌ Укажи корректную цену от 1 до 100 000 000 ₪, например: <code>/sell заточка 500</code>",
                parse_mode="HTML"
            )
            return

        resolved = find_item_by_name_or_id(raw_item)
        if not resolved:
            safe_raw = html.escape(raw_item)
            await message.answer(
                f"❌ Не удалось опознать предмет «{safe_raw}».\n"
                "Используй /sell без параметров, чтобы выбрать предмет из инвентаря.",
                parse_mode="HTML"
            )
            return

        item_id, item_type, item_name = resolved
        ok, listing, err = await create_market_listing(db, user_id, b_id, item_id, price, item_type=item_type)
        if not ok:
            err_msg = html.escape(str(err or "Ошибка выставления"))
            await message.answer(f"❌ Ошибка выставления: {err_msg}", parse_mode="HTML")
            return

        fee_est, payout_est, is_holiday = _calc_market_fee(price)
        fee_line = (
            f"🎄 <b>Комиссия Базара (0%):</b> <code>0.00 ₪</code> (налоговые каникулы!)\n"
            if is_holiday
            else f"💸 <b>Комиссия Базара (5%):</b> <code>-{fee_est:,.2f} ₪</code>\n"
        )

        safe_name = html.escape(item_name)
        resp = (
            f"🏷 <b>ЛОТ #{listing['id']} УСПЕШНО ВЫСТАВЛЕН НА БАЗАР!</b>\n\n"
            f"📦 <b>Предмет:</b> {safe_name}\n"
            f"💰 <b>Цена продажи:</b> <code>{price:,.2f} ₪</code>\n"
            f"{fee_line}"
            f"💵 <b>Ты получишь при покупке:</b> <code>+{payout_est:,.2f} ₪</code>\n\n"
            f"<i>Предмет перемещен на эскроу-склад Базара. Ты можешь снять его в /market в разделе «Мои лоты».</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Мои лоты", callback_data="market_my_lots:1")],
            [InlineKeyboardButton(text="🛒 В Барахолку", callback_data="market_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await message.answer(resp, reply_markup=kb, parse_mode="HTML")
        try:
            from common.task_manager import spawn_task
            spawn_task(
                maybe_announce_market_listing(message.bot, b_id, item_name, price, stream=stream),
                name="market_lot_announce",
            )
        except Exception:
            pass
        return

    # Интерактивный режим: /sell без параметров
    active_items = await _load_user_active_items_for_update(db, user_id, b_id)
    sellable = get_user_sellable_items_list(active_items)

    if not sellable:
        text = (
            "🎒 <b>ПРОДАЖА ПРЕДМЕТОВ НА БАЗАРЕ</b>\n\n"
            "Твой инвентарь пуст, нищеброд! Тебе нечего выставить на продажу.\n"
            "Выбей лут из кейсов /lootbox, купи в /shop или добудь на /work и в грабежах /rob."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="📦 Лутбоксы (/lootbox)", callback_data="shop_cat_lootbox"),
                InlineKeyboardButton(text="💼 Биржа (/work)", callback_data="work_main_hub"),
            ],
            [InlineKeyboardButton(text="🏬 В Магазин (/shop)", callback_data="shop_main_hub")],
            [InlineKeyboardButton(text="🛒 В Барахолку", callback_data="market_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await _render_market_view(message, text, kb, category="market")
        return

    per_page = 6
    total_pages = max(1, math.ceil(len(sellable) / per_page))
    page_items = sellable[:per_page]
    text = (
        f"🎒 <b>ВЫБЕРИ ПРЕДМЕТ ДЛЯ ПРОДАЖИ (Стр. 1/{total_pages}):</b>\n\n"
        "Нажми на предмет ниже — покажем цену в /shop и готовые пресеты:\n"
        "<i>(Или сразу: <code>/sell &lt;название&gt; &lt;цена&gt;</code>)</i>"
    )
    buttons: List[List[InlineKeyboardButton]] = []
    for s_id, s_type, s_name in page_items:
        btn_text = _format_sellable_button_label(active_items, s_id, s_type, s_name)
        buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"market_sell_item:{s_id}")])

    if total_pages > 1:
        buttons.append([
            InlineKeyboardButton(text="◀️", callback_data="market_noop"),
            InlineKeyboardButton(text=f"Стр. 1/{total_pages}", callback_data="market_sell_menu:1"),
            InlineKeyboardButton(text="▶️", callback_data="market_sell_menu:2"),
        ])

    buttons.append([InlineKeyboardButton(text="⬅️ Назад на Базар", callback_data="market_main_hub")])
    buttons.append([InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")])
    await _render_market_view(message, text, InlineKeyboardMarkup(inline_keyboard=buttons), category="market")


# -----------------------------------------------------------------------------
# Telegram Callback Query Handlers
# -----------------------------------------------------------------------------

@market_router.callback_query(F.data == "market_noop")
async def cb_market_noop(callback: types.CallbackQuery):
    """Заглушка для неактивных кнопок пагинации."""
    from common.bot_helpers import safe_callback_answer
    await safe_callback_answer(callback)


@market_router.callback_query(F.data == "market_main_hub")
async def cb_market_main_hub(callback: types.CallbackQuery, board_id: str | None = None):
    """Возврат в главное меню Барахолки."""
    from common.bot_helpers import safe_callback_answer
    try:
        user_id = callback.from_user.id
        db = await get_pool()
        wallet_balance = await get_user_global_balance(db, user_id)
        counts = await get_market_category_counts(db, user_id=user_id)
        text = _format_market_hub_text(wallet_balance, counts)
        kb = build_market_main_menu_kb(counts=counts)
        await _render_market_view(callback, text, kb, category="market")
    finally:
        await safe_callback_answer(callback)


@market_router.callback_query(F.data.startswith("market_cat:") | F.data.startswith("market_cat_"))
async def cb_market_cat(callback: types.CallbackQuery, board_id: str | None = None):
    """Просмотр категории каталога с пагинацией и сортировкой."""
    from common.bot_helpers import safe_callback_answer
    try:
        user_id = callback.from_user.id
        raw = callback.data

        # Разбираем формат: market_cat:<category>:<sort>:<page> или market_cat_<category>
        if ":" in raw:
            parts = raw.split(":")
            category = parts[1] if len(parts) > 1 else "all"
            sort_order = parts[2] if len(parts) > 2 else "price_asc"
            page = int(parts[3]) if len(parts) > 3 and _is_ascii_digits(parts[3]) else 1
        else:
            category = raw.replace("market_cat_", "")
            sort_order = "price_asc"
            page = 1

        db = await get_pool()
        canon_cat = _canonicalize_market_category(category)
        cat_filter = None if category == "all" else (canon_cat or category)
        items, total_pages, total_count = await get_market_catalog(db, category=cat_filter, sort_order=sort_order, page=page, per_page=5)

        cat_name = MARKET_CATEGORIES.get(canon_cat or category, "Все лоты")
        sort_labels = {"price_asc": "Дешевле", "price_desc": "Дороже", "newest": "Новые"}
        sort_label = sort_labels.get(sort_order, "По цене")

        lines = [
            f"🛒 <b>КАТАЛОГ БАРАХОЛКИ — {cat_name}</b>",
            f"Сортировка: <b>{sort_label}</b> | Лотов: <b>{total_count}</b> (Стр. {page}/{total_pages})",
            "<code>────────────────────────</code>",
        ]

        if not items:
            lines.append("\n📭 <b>На рынке пока нет товаров. Будь первым, кто выставит лот!</b>")
            lines.append("<i>Жми «Выставить свой лот» ниже — или сразу <code>/sell &lt;предмет&gt; &lt;цена&gt;</code></i>")
        else:
            for it in items:
                p_str = f"{int(it['price']):,} ₪" if it['price'].is_integer() else f"{it['price']:,.2f} ₪"
                badge = _format_lot_meta_badge(it.get("item_data") or {})
                is_own = " <i>(твой лот)</i>" if it["seller_id"] == user_id else ""
                safe_item_name = html.escape(it['item_name'])
                lines.append(f"• <b>{safe_item_name}</b>{badge} — <code>{p_str}</code>{is_own}")

        text = "\n".join(lines)
        kb = build_market_catalog_kb(category, sort_order, page, total_pages, items)
        await _render_market_view(callback, text, kb, category="market")
    finally:
        await safe_callback_answer(callback)


@market_router.callback_query(F.data.startswith("market_lot:"))
async def cb_market_lot(callback: types.CallbackQuery, board_id: str | None = None):
    """Детальный просмотр лота на Базаре."""
    from common.bot_helpers import safe_callback_answer
    try:
        user_id = callback.from_user.id
        parts = callback.data.split(":")
        raw_id = parts[1] if len(parts) > 1 else ""
        lot_id = int(raw_id) if _is_ascii_digits(raw_id) else 0
        category = parts[2] if len(parts) > 2 else ""
        sort_order = parts[3] if len(parts) > 3 else "price_asc"
        page = int(parts[4]) if len(parts) > 4 and _is_ascii_digits(parts[4]) else 1

        db = await get_pool()
        lot = await get_market_listing(db, lot_id)

        if not lot or lot["status"] != "active":
            await safe_callback_answer(callback, "❌ Этот лот уже продан или снят с продажи.", show_alert=True)
            return

        price = lot["price"]
        price_str = f"{int(price):,} ₪" if price.is_integer() else f"{price:,.2f} ₪"
        is_seller = (lot["seller_id"] == user_id)

        meta = lot.get("item_data", {})
        desc_lines = []
        if meta.get("is_permanent"):
            desc_lines.append("✨ <b>Статус:</b> <code>ВЕЧНЫЙ ПРЕДМЕТ (Permanent)</code>")
        elif meta.get("remaining_seconds"):
            rem_h = int(meta["remaining_seconds"] / 3600)
            desc_lines.append(f"⏳ <b>Остаток срока:</b> <code>{rem_h} часов</code>")

        if meta.get("durability") is not None and not isinstance(meta.get("durability"), bool):
            desc_lines.append(f"🔧 <b>Прочность:</b> <code>{float(meta['durability']):.0f}%</code>")

        if meta.get("charges") is not None and not isinstance(meta.get("charges"), bool):
            try:
                ch_val = int(meta["charges"])
                if ch_val >= 1:
                    desc_lines.append(f"🔋 <b>Зарядов:</b> <code>{ch_val} шт.</code>")
            except (TypeError, ValueError):
                pass
        if meta.get("defense"):
            desc_lines.append(f"🛡 <b>Защита:</b> +{meta['defense']}")
        if meta.get("toxicity"):
            desc_lines.append(f"☣ <b>Токсичность:</b> +{meta['toxicity']}")

        desc_text = "\n".join(desc_lines)
        if desc_text:
            desc_text = f"\n{desc_text}\n"

        fee_est, payout_est, is_holiday = _calc_market_fee(price)
        fee_line = (
            f"🎄 <b>Комиссия рынка (0%):</b> <code>0.00 ₪</code> <i>(налоговые каникулы, продавец получит {payout_est:,.2f} ₪)</i>\n"
            if is_holiday
            else f"🏛 <b>Комиссия рынка (5%):</b> <code>{fee_est:,.2f} ₪</code> <i>(продавец получит {payout_est:,.2f} ₪)</i>\n"
        )

        wallet_balance = await get_user_global_balance(db, user_id)
        balance_line = ""
        if is_seller:
            balance_line = "👤 <i>Это твой лот — можешь снять его ниже без комиссии.</i>\n"
        else:
            if wallet_balance >= price:
                balance_line = f"💰 <b>Твой кошелек:</b> <code>{wallet_balance:,.2f} ₪</code> ✅\n"
            else:
                deficit = price - wallet_balance
                balance_line = (
                    f"💰 <b>Твой кошелек:</b> <code>{wallet_balance:,.2f} ₪</code> "
                    f"(⚠️ не хватает <code>{deficit:,.2f} ₪</code> — добей на /work)\n"
                )

        safe_lot_name = html.escape(lot['item_name'])
        text = (
            f"🏷 <b>ЛОТ #{lot['id']}: {safe_lot_name}</b>\n\n"
            f"📁 <b>Категория:</b> {MARKET_CATEGORIES.get(lot['item_type'], lot['item_type'])}\n"
            f"💰 <b>Цена лота:</b> <code>{price_str}</code>\n"
            f"{balance_line}"
            f"{fee_line}"
            f"{desc_text}\n"
            f"🛡 <i>Товар депонирован на эскроу-складе и передается покупателю моментально.</i>"
        )

        kb_rows = []
        if is_seller:
            kb_rows.append([InlineKeyboardButton(text=f"❌ Снять с продажи #{lot['id']}", callback_data=f"market_cancel:{lot['id']}")])
        else:
            kb_rows.append([InlineKeyboardButton(text=f"💰 Купить за {price_str}", callback_data=f"market_buy:{lot['id']}")])

        cat = category or lot.get('item_type', 'all')
        kb_rows.append([
            InlineKeyboardButton(text="◀️ Назад в каталог", callback_data=f"market_cat:{cat}:{sort_order}:{page}"),
            InlineKeyboardButton(text="🛒 Главная Базара", callback_data="market_main_hub"),
        ])
        kb_rows.append([
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ])

        await _render_market_view(callback, text, InlineKeyboardMarkup(inline_keyboard=kb_rows), category="market")
    finally:
        await safe_callback_answer(callback)


@market_router.callback_query(F.data.startswith("market_buy:") | F.data.startswith("market_buy_"))
async def cb_market_buy(callback: types.CallbackQuery, board_id: str | None = None):
    """Покупка лота на Базаре."""
    from common.bot_helpers import safe_callback_answer
    answered = False
    try:
        b_id = board_id or "b"
        buyer_id = callback.from_user.id
        raw = callback.data
        raw_id = raw.split(":", 1)[1] if ":" in raw else raw.replace("market_buy_", "")
        lot_id = int(raw_id) if _is_ascii_digits(raw_id) else 0

        db = await get_pool()

        # Мут-гард: замученным нельзя покупать на базаре
        from common.database import is_shadow_muted as check_db_shadow_muted
        from common.bot_helpers import check_user_is_muted
        if await check_db_shadow_muted(buyer_id, b_id, db=db) or await check_user_is_muted(db, buyer_id, b_id):
            answered = True
            await safe_callback_answer(callback, "🔇 Замученным нельзя покупать на базаре.", show_alert=True)
            return

        # Розыск 5★
        try:
            from common.bot_helpers import _get_user_active_items
            b_items = await _get_user_active_items(db, buyer_id, b_id)
            if int(b_items.get("wanted_stars", 0) or 0) >= 5:
                answered = True
                await safe_callback_answer(
                    callback,
                    "🚨 Вы в федеральном розыске (5★)! Покупки на Базаре заблокированы полицией.",
                    show_alert=True,
                )
                return
        except Exception as e:
            logger.warning(f"Error checking wanted status in cb_market_buy: {e}")

        ok, seller_id, price, payout, fee, item_dict, err = await buy_market_listing(db, lot_id, buyer_id, b_id)

        if not ok:
            answered = True
            await safe_callback_answer(callback, f"❌ {str(err or 'Ошибка покупки')}"[:195], show_alert=True)
            return

        # Отправляем уведомление продавцу
        item_name = item_dict.get("item_name", "Предмет") if item_dict else "Предмет"
        await notify_seller_lot_sold(callback.bot, seller_id, item_name, price, payout, fee)

        price_str = f"{int(price):,} ₪" if price.is_integer() else f"{price:,.2f} ₪"
        safe_item_name = html.escape(item_name)
        fee_line = (
            f"🎄 <b>Комиссия Абу (0%):</b> <code>0.00 ₪</code> (налоговые каникулы!)\n\n"
            if fee <= 0 and is_tax_holiday_active()
            else f"🏛 <b>Комиссия Абу (5%):</b> <code>{fee:,.2f} ₪</code>\n\n"
        )
        text = (
            f"🎉 <b>ПОКУПКА УСПЕШНО СОВЕРШЕНА!</b>\n\n"
            f"📦 <b>Куплен предмет:</b> <b>{safe_item_name}</b>\n"
            f"💸 <b>Списано с кошелька:</b> <code>{price_str}</code>\n"
            f"{fee_line}"
            f"<i>Предмет зачислен в твой инвентарь и готов к использованию!</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎒 Мой Инвентарь (/inv)", callback_data="avatar_view")],
            [InlineKeyboardButton(text="◀️ Назад на Базар", callback_data="market_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await _render_market_view(callback, text, kb, category="market")
        answered = True
        await safe_callback_answer(callback, "✅ Предмет успешно куплен!", show_alert=False)
    finally:
        if not answered:
            await safe_callback_answer(callback)



@market_router.message(Command("buy_market", "market_buy", "купить_рынок", "купить_лот", ignore_case=True, ignore_mention=True))
async def cmd_buy_market(message: types.Message, board_id: str | None = None, stream: str = 'ru') -> None:
    """Прямая покупка лота по номеру: /buy_market <номер_лота>."""
    b_id = board_id or "b"
    buyer_id = message.from_user.id if message.from_user else message.chat.id
    db = await get_pool()

    # Мут-гард
    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted
    if await check_db_shadow_muted(buyer_id, b_id, db=db) or await check_user_is_muted(db, buyer_id, b_id):
        await message.answer("🔇 Замученным нельзя покупать на базаре.")
        return

    # Розыск 5★
    try:
        from common.bot_helpers import _get_user_active_items
        b_items = await _get_user_active_items(db, buyer_id, b_id)
        if int(b_items.get("wanted_stars", 0) or 0) >= 5:
            await message.answer(
                "🚨 <b>СЛУЖБА ФИНАНСОВОГО МОНИТОРИНГА АБУ:</b>\n"
                "Вы находитесь в федеральном розыске (5★)! Покупки на Базаре заблокированы полицией.\n"
                "Сбросьте розыск через взятку (<code>/bribe_cop</code>) или отсидите срок!",
                parse_mode="HTML"
            )
            return
    except Exception as e:
        logger.warning(f"Error checking wanted status in cmd_buy_market: {e}")

    parts = (message.text or "").split()[1:]
    if not parts or not _is_ascii_digits(parts[0]):
        await message.answer(
            "⚠️ <b>Укажи номер лота для покупки!</b>\n"
            "Пример: <code>/buy_market 12</code>\n\n"
            "Посмотреть каталог лотов: /market",
            parse_mode="HTML"
        )
        return

    lot_id = int(parts[0])
    ok, seller_id, price, payout, fee, item_dict, err = await buy_market_listing(db, lot_id, buyer_id, b_id)
    if not ok:
        err_msg = html.escape(str(err or "Ошибка покупки"))
        await message.answer(f"❌ Ошибка покупки: {err_msg}", parse_mode="HTML")
        return

    item_name = item_dict.get("item_name", "Предмет") if item_dict else "Предмет"
    await notify_seller_lot_sold(message.bot, seller_id, item_name, price, payout, fee)

    price_str = f"{int(price):,} ₪" if price.is_integer() else f"{price:,.2f} ₪"
    safe_name = html.escape(item_name)
    fee_line = (
        f"🎄 <b>Комиссия Абу (0%):</b> <code>0.00 ₪</code> (налоговые каникулы!)\n\n"
        if fee <= 0 and is_tax_holiday_active()
        else f"🏛 <b>Комиссия Абу (5%):</b> <code>{fee:,.2f} ₪</code>\n\n"
    )
    text = (
        f"🎉 <b>ПОКУПКА УСПЕШНО СОВЕРШЕНА!</b>\n\n"
        f"📦 <b>Куплен предмет:</b> <b>{safe_name}</b> (лот #{lot_id})\n"
        f"💸 <b>Списано с кошелька:</b> <code>{price_str}</code>\n"
        f"{fee_line}"
        f"<i>Предмет зачислен в твой инвентарь и готов к использованию!</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎒 Мой Инвентарь (/inv)", callback_data="avatar_view")],
        [InlineKeyboardButton(text="🛒 Назад на Базар", callback_data="market_main_hub")],
        [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
    ])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@market_router.message(Command("cancel_market", "market_cancel", "снять_рынок", "снять_лот", ignore_case=True, ignore_mention=True))
async def cmd_cancel_market(message: types.Message, board_id: str | None = None, stream: str = 'ru') -> None:
    """Снятие лота с продажи по номеру: /cancel_market <номер_лота>."""
    b_id = board_id or "b"
    user_id = message.from_user.id if message.from_user else message.chat.id
    db = await get_pool()

    parts = (message.text or "").split()[1:]
    if not parts or not _is_ascii_digits(parts[0]):
        await message.answer(
            "⚠️ <b>Укажи номер лота для снятия!</b>\n"
            "Пример: <code>/cancel_market 12</code>\n\n"
            "Посмотреть свои лоты: /my_lots",
            parse_mode="HTML"
        )
        return

    lot_id = int(parts[0])
    ok, item_dict, err = await cancel_market_listing(db, lot_id, user_id, b_id)
    if not ok:
        err_msg = html.escape(str(err or "Ошибка снятия лота"))
        await message.answer(f"❌ Ошибка: {err_msg}", parse_mode="HTML")
        return

    item_name = item_dict.get("item_name", "Предмет") if item_dict else "Предмет"
    safe_name = html.escape(item_name)
    text = (
        f"✅ <b>ЛОТ #{lot_id} СНЯТ С ПРОДАЖИ</b>\n\n"
        f"📦 Предмет <b>{safe_name}</b> возвращен в твой инвентарь."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Мои лоты", callback_data="market_my_lots:1")],
        [InlineKeyboardButton(text="🛒 Главная Базара", callback_data="market_main_hub")],
        [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
    ])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")

@market_router.message(Command("my_lots", "мои_лоты", "mylots", ignore_case=True, ignore_mention=True))
async def cmd_my_lots(message: types.Message, board_id: str | None = None):
    """Просмотр активных лотов пользователя с безопасной пагинацией."""
    user_id = message.from_user.id
    db = await get_pool()

    parts = (message.text or "").split()[1:]
    page = int(parts[0]) if parts and _is_ascii_digits(parts[0]) else 1

    items, total_pages, total_count = await get_user_listings(db, user_id, status="active", page=page, per_page=5)

    if total_count == 0:
        text = (
            "📦 <b>МОИ АКТИВНЫЕ ЛОТЫ</b>\n\n"
            "У тебя пока нет активных лотов на Базаре.\n"
            "Выстави ненужный шмот командой /sell!"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🏷 Продать предмет (/sell)", callback_data="market_sell_menu")],
            [InlineKeyboardButton(text="🛒 На Базар (/market)", callback_data="market_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await message.answer(text, reply_markup=kb, parse_mode="HTML")
        return

    lines = [
        f"📦 <b>ТВОИ АКТИВНЫЕ ЛОТЫ НА БАЗАРЕ:</b> (Стр. {page}/{total_pages}, всего: {total_count})\n",
    ]
    for lot in items:
        p_str = f"{int(lot['price']):,} ₪" if lot['price'].is_integer() else f"{lot['price']:,.2f} ₪"
        safe_name = html.escape(lot['item_name'])
        lines.append(f"• Лот <b>#{lot['id']}</b>: {safe_name} — <code>{p_str}</code>")

    kb = build_my_lots_kb(items, page, total_pages)
    await message.answer("\n".join(lines), reply_markup=kb, parse_mode="HTML")


@market_router.callback_query(F.data.startswith("market_my_lots"))
async def cb_market_my_lots(callback: types.CallbackQuery, board_id: str | None = None):
    """Список активных лотов пользователя с пагинацией."""
    from common.bot_helpers import safe_callback_answer
    try:
        user_id = callback.from_user.id
        db = await get_pool()

        raw = callback.data
        page = 1
        if ":" in raw:
            p_str = raw.split(":", 1)[1]
            if _is_ascii_digits(p_str):
                page = int(p_str)

        items, total_pages, total_count = await get_user_listings(db, user_id, status="active", page=page, per_page=5)

        if total_count == 0:
            text = (
                "📦 <b>МОИ АКТИВНЫЕ ЛОТЫ</b>\n\n"
                "У тебя пока нет активных лотов на Базаре.\n"
                "Выстави ненужный шмот, пушки или кейсы командой /sell!"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏷 Продать предмет (/sell)", callback_data="market_sell_menu")],
                [
                    InlineKeyboardButton(text="📋 Все лоты", callback_data="market_cat:all:price_asc:1"),
                    InlineKeyboardButton(text="🏛 Аукцион", callback_data="auc_page:1"),
                ],
                [InlineKeyboardButton(text="◀️ Назад на Базар", callback_data="market_main_hub")],
                [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
            ])
            await _render_market_view(callback, text, kb, category="market", prefer_banner=False)
            return

        lines = [
            f"📦 <b>ТВОИ АКТИВНЫЕ ЛОТЫ НА БАЗАРЕ:</b> (Стр. {page}/{total_pages}, всего: {total_count})\n",
        ]
        for lot in items:
            p_str = f"{int(lot['price']):,} ₪" if lot['price'].is_integer() else f"{lot['price']:,.2f} ₪"
            safe_name = html.escape(lot['item_name'])
            lines.append(f"• Лот <b>#{lot['id']}</b>: {safe_name} — <code>{p_str}</code>")

        kb = build_my_lots_kb(items, page, total_pages)
        text = "\n".join(lines)
        await _render_market_view(callback, text, kb, category="market", prefer_banner=False)
    finally:
        await safe_callback_answer(callback)


@market_router.callback_query(F.data.startswith("market_cancel:") | F.data.startswith("market_cancel_"))
async def cb_market_cancel(callback: types.CallbackQuery, board_id: str | None = None):
    """Снятие лота с продажи и возврат предмета владельцу."""
    from common.bot_helpers import safe_callback_answer
    answered = False
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        raw = callback.data
        raw_id = raw.split(":", 1)[1] if ":" in raw else raw.replace("market_cancel_", "")
        lot_id = int(raw_id) if _is_ascii_digits(raw_id) else 0

        db = await get_pool()
        ok, item_dict, err = await cancel_market_listing(db, lot_id, user_id, b_id)

        if not ok:
            answered = True
            await safe_callback_answer(callback, f"❌ {str(err or 'Ошибка снятия')}"[:195], show_alert=True)
            return

        item_name = item_dict.get("item_name", "Предмет") if item_dict else "Предмет"
        safe_name = html.escape(item_name)
        text = (
            f"✅ <b>ЛОТ #{lot_id} СНЯТ С ПРОДАЖИ</b>\n\n"
            f"📦 Предмет <b>{safe_name}</b> возвращен в твой инвентарь."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Мои лоты", callback_data="market_my_lots:1")],
            [InlineKeyboardButton(text="◀️ Назад на Базар", callback_data="market_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await _render_market_view(callback, text, kb, category="market", prefer_banner=False)
        answered = True
        await safe_callback_answer(callback, "✅ Лот снят с продажи", show_alert=False)
    finally:
        if not answered:
            await safe_callback_answer(callback)


@market_router.callback_query(F.data.startswith("market_sell_menu"))
async def cb_market_sell_menu(callback: types.CallbackQuery, board_id: str | None = None):
    """Интерактивное меню выбора предмета для продажи с пагинацией."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⚠️ Это не твоё меню продажи! Открой своё через /sell.", show_alert=True)
        return
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        db = await get_pool()
        active_items = await _load_user_active_items_for_update(db, user_id, b_id)
        sellable = get_user_sellable_items_list(active_items)

        raw = callback.data
        page = 1
        if ":" in raw:
            p_str = raw.split(":", 1)[1]
            if _is_ascii_digits(p_str):
                page = int(p_str)

        if not sellable:
            text = (
                "🎒 <b>ПРОДАЖА ПРЕДМЕТОВ НА БАЗАРЕ</b>\n\n"
                "Твой инвентарь пуст, нищеброд! Тебе нечего выставить на продажу.\n"
                "Выбей лут из кейсов /lootbox, купи в /shop или добудь на /work и в грабежах /rob."
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="📦 Лутбоксы (/lootbox)", callback_data="shop_cat_lootbox"),
                    InlineKeyboardButton(text="💼 Биржа (/work)", callback_data="work_main_hub"),
                ],
                [InlineKeyboardButton(text="🏬 В Магазин (/shop)", callback_data="shop_main_hub")],
                [InlineKeyboardButton(text="◀️ Назад на Базар", callback_data="market_main_hub")],
                [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
            ])
            await _render_market_view(callback, text, kb, category="market")
            return

        per_page = 6
        total_pages = max(1, math.ceil(len(sellable) / per_page))
        page = max(1, min(page, total_pages))
        start_idx = (page - 1) * per_page
        page_items = sellable[start_idx:start_idx + per_page]

        text = (
            f"🎒 <b>ВЫБЕРИ ПРЕДМЕТ ДЛЯ ПРОДАЖИ (Стр. {page}/{total_pages}):</b>\n\n"
            "Нажми на предмет ниже — покажем цену в /shop и готовые пресеты:\n"
            "<i>(Или введи: <code>/sell &lt;предмет&gt; &lt;цена&gt;</code>)</i>"
        )
        buttons: List[List[InlineKeyboardButton]] = []
        for s_id, s_type, s_name in page_items:
            btn_text = _format_sellable_button_label(active_items, s_id, s_type, s_name)
            buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"market_sell_item:{s_id}")])

        if total_pages > 1:
            nav_row: List[InlineKeyboardButton] = []
            if page > 1:
                nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"market_sell_menu:{page-1}"))
            else:
                nav_row.append(InlineKeyboardButton(text="◀️", callback_data="market_noop"))
            nav_row.append(InlineKeyboardButton(text=f"Стр. {page}/{total_pages}", callback_data=f"market_sell_menu:{page}"))
            if page < total_pages:
                nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"market_sell_menu:{page+1}"))
            else:
                nav_row.append(InlineKeyboardButton(text="▶️", callback_data="market_noop"))
            buttons.append(nav_row)

        buttons.append([InlineKeyboardButton(text="◀️ Назад на Базар", callback_data="market_main_hub")])
        buttons.append([InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")])
        await _render_market_view(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons), category="market")
    finally:
        await safe_callback_answer(callback)


@market_router.callback_query(F.data.startswith("market_sell_item:"))
async def cb_market_sell_item(callback: types.CallbackQuery, board_id: str | None = None):
    """Выбор цены для выставления выбранного предмета с пресетами."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⚠️ Это не твоё меню продажи! Открой своё через /sell.", show_alert=True)
        return
    try:
        item_id = callback.data.split(":", 1)[1]
        clean_id = item_id.lower().strip()
        detected_type, item_name, _ = classify_item(item_id)
        safe_name = html.escape(item_name)

        tax_note = (
            "<i>🎄 Налоговые каникулы: комиссия 0% — вся сумма уйдёт продавцу!</i>"
            if is_tax_holiday_active()
            else "<i>Налог Абу 5% будет удержан с продавца при покупке.</i>"
        )
        if detected_type == "clothing":
            try:
                from wardrobe_engine import is_wardrobe_item_broken
                db = await get_pool()
                b_id = board_id or "b"
                s_items = await _load_user_active_items_for_update(db, callback.from_user.id, b_id)
                if s_items and (s_items.get(f"owned_{clean_id}") or s_items.get(clean_id)):
                    if is_wardrobe_item_broken(s_items, clean_id):
                        await safe_callback_answer(
                            callback,
                            "❌ Нельзя выставить сломанную вещь — сначала почини её через /repair!",
                            show_alert=True,
                        )
                        return
                    is_perm = bool(s_items.get(f"{clean_id}_is_permanent", False))
                    exp_ts = s_items.get(f"{clean_id}_expires")
                    if clean_id == "hat_tinfoil" and exp_ts is None:
                        exp_ts = s_items.get("tinfoil_until") or s_items.get("tinfoil_hat")
                    if not is_perm and _is_ts_expired(exp_ts, time.time()):
                        await safe_callback_answer(callback, "⏳ Срок действия этого предмета уже истёк.", show_alert=True)
                        return
            except Exception as e:
                logger.debug("Clothing precheck skipped in cb_market_sell_item: %s", e)

        charge_count = 1
        charge_note = ""
        if clean_id in ("extinguisher_obep", "extinguisher"):
            try:
                db = await get_pool()
                b_id = board_id or "b"
                s_items = await _load_user_active_items_for_update(db, callback.from_user.id, b_id)
                charge_count = _parse_extinguisher_charges(
                    s_items.get("extinguisher_obep_charges"),
                    default=1 if s_items.get("extinguisher_obep") else 0,
                )
            except Exception:
                charge_count = 1
            if charge_count <= 0:
                await safe_callback_answer(callback, "❌ Твой Огнетушитель ОБЭП пуст (0 зарядов).", show_alert=True)
                return
            if charge_count > 1:
                charge_note = f"⚠️ <i>ВНИМАНИЕ: выставляются ВСЕ <b>{charge_count} зар.</b> одним лотом!</i>\n"

        base_ref = _lookup_reference_shop_price(item_id)
        ref_price = (base_ref * charge_count) if (base_ref is not None and charge_count > 1) else base_ref
        preset_rows: List[List[InlineKeyboardButton]] = []
        if ref_price is not None:
            if charge_count > 1:
                presets: List[int] = []
                for pct in (0.50, 0.70, 0.90):
                    pv = _round_to_10_min_50(ref_price * pct)
                    if pv not in presets:
                        presets.append(pv)
                suggested = _round_to_10_min_50(ref_price * 0.70)
            else:
                presets = get_market_price_presets(item_id)
                suggested = get_suggested_market_price(item_id)
            row: List[InlineKeyboardButton] = []
            for p_val in presets:
                label = f"⭐ {p_val:,} ₪" if p_val == suggested else f"{p_val:,} ₪"
                row.append(InlineKeyboardButton(text=label.replace(",", " "), callback_data=f"market_do_sell:{item_id}:{p_val}"))
            preset_rows.append(row)
        else:
            presets = get_market_price_presets(item_id)
            preset_rows.append([
                InlineKeyboardButton(text=f"{p_val} ₪", callback_data=f"market_do_sell:{item_id}:{p_val}")
                for p_val in presets[:3]
            ])
            if len(presets) > 3:
                preset_rows.append([
                    InlineKeyboardButton(text=f"{p_val} ₪", callback_data=f"market_do_sell:{item_id}:{p_val}")
                    for p_val in presets[3:]
                ])

        ref_note = (
            f"<i>Цена в /shop: ~{ref_price:,} ₪ (пресеты: 50% / 70% / 90%).</i>\n"
            if ref_price is not None
            else ""
        )
        text = (
            f"🏷 <b>ВЫСТАВЛЕНИЕ НА ПРОДАЖУ: {safe_name}</b>\n\n"
            f"{charge_note}"
            f"{ref_note}"
            f"Выбери готовую цену из кнопок ниже или отправь в чат точную сумму:\n"
            f"<code>/sell {item_id} [цена]</code>\n\n"
            f"{tax_note}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            *preset_rows,
            [
                InlineKeyboardButton(text="◀️ Назад к предметам", callback_data="market_sell_menu"),
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ]
        ])
        await _render_market_view(callback, text, kb, category="market")
    finally:
        await safe_callback_answer(callback)


@market_router.callback_query(F.data.startswith("market_do_sell:"))
async def cb_market_do_sell(callback: types.CallbackQuery, board_id: str | None = None):
    """Создание лота по нажатию кнопки готового пресета цены."""
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⚠️ Это не твоё меню продажи! Открой своё через /sell.", show_alert=True)
        return
    answered = False
    try:
        b_id = board_id or "b"
        user_id = callback.from_user.id
        parts = callback.data.split(":")
        if len(parts) != 3:
            answered = True
            await safe_callback_answer(callback, "❌ Некорректный формат данных лота.", show_alert=True)
            return

        item_id = parts[1]
        price = parse_market_price(parts[2])
        if price is None:
            answered = True
            await safe_callback_answer(callback, "❌ Некорректная цена.", show_alert=True)
            return

        db = await get_pool()

        # Мут-гард: замученным нельзя выставлять лоты
        from common.database import is_shadow_muted as check_db_shadow_muted
        from common.bot_helpers import check_user_is_muted
        if await check_db_shadow_muted(user_id, b_id, db=db) or await check_user_is_muted(db, user_id, b_id):
            answered = True
            await safe_callback_answer(callback, "🔇 Замученным нельзя торговать на базаре.", show_alert=True)
            return

        # Розыск 5★
        try:
            from common.bot_helpers import _get_user_active_items
            s_items = await _get_user_active_items(db, user_id, b_id)
            if int(s_items.get("wanted_stars", 0) or 0) >= 5:
                answered = True
                await safe_callback_answer(
                    callback,
                    "🚨 Вы в федеральном розыске (5★)! Выставление лотов заблокировано полицией.",
                    show_alert=True,
                )
                return
        except Exception as e:
            logger.warning(f"Error checking wanted status in cb_market_do_sell: {e}")

        ok, listing, err = await create_market_listing(db, user_id, b_id, item_id, price)

        if not ok:
            answered = True
            await safe_callback_answer(callback, f"❌ {str(err or 'Ошибка выставления')}"[:195], show_alert=True)
            return

        item_name = listing["item_name"]
        fee_est, payout_est, is_holiday = _calc_market_fee(price)
        safe_name = html.escape(item_name)
        fee_note = "0% — налоговые каникулы!" if is_holiday else "за вычетом 5% Абу"

        text = (
            f"🏷 <b>ЛОТ #{listing['id']} ВЫСТАВЛЕН НА БАЗАР!</b>\n\n"
            f"📦 <b>Товар:</b> {safe_name}\n"
            f"💰 <b>Цена:</b> <code>{price:,.2f} ₪</code>\n"
            f"💵 <b>Выплата продавцу:</b> <code>+{payout_est:,.2f} ₪</code> ({fee_note})\n\n"
            f"<i>Предмет перемещен на эскроу-склад Базара.</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Мои лоты", callback_data="market_my_lots:1")],
            [InlineKeyboardButton(text="◀️ Назад на Базар", callback_data="market_main_hub")],
            [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
        ])
        await _render_market_view(callback, text, kb, category="market")
        try:
            from common.task_manager import spawn_task
            spawn_task(
                maybe_announce_market_listing(callback.bot, b_id, item_name, price),
                name="market_lot_announce_cb",
            )
        except Exception:
            pass
        answered = True
        await safe_callback_answer(callback, "✅ Лот успешно выставлен!", show_alert=False)
    finally:
        if not answered:
            await safe_callback_answer(callback)
