# -*- coding: utf-8 -*-
"""
daily_abu_airdrop_engine.py — Ежесуточный честный аирдроп Фонда Абу + грант ньюфагам.

Два независимых механизма:
1. DAILY FAIR AIRDROP (run once per 24h):
   - Квалификация: автор написал > 2 постов за последние 24 часа (НЕ теневых).
   - Выбор победителей: random.sample с РАВНЫМИ шансами — ни один спамер не имеет
     преимущества перед тем, кто написал 3 хороших поста.
   - Пул: 4 000..15 000 ₪ × N победителей (min 8, max 20), списывается из Фонда Абу.
   - Уведомление: ЛС + алерт в БД + публичный анонс в /b/ и /thread/.

2. NEWBIE FIRST POST GRANT (вызывается при публикации каждого поста):
   - Условие: posts_count <= 3 после текущего поста И грант ещё не выдавался
     (флаг `newbie_abu_grant` в Users.active_items).
   - Награда: 500 ₪ из Фонда Абу.
   - Уведомление: ЛС пользователю.
"""

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

from aiogram import Bot

logger = logging.getLogger("daily_abu_airdrop")

MSK = timezone(timedelta(hours=3))

# ─── Конфиг ───────────────────────────────────────────────────────────────────
DAILY_MIN_POSTS_QUALIFY = 2          # > 2 постов за 24ч для участия в аирдропе
DAILY_WINNER_COUNT_MIN = 8           # Минимум победителей (рандомим от 8 до 20)
DAILY_WINNER_COUNT_MAX = 20          # Максимум победителей
DAILY_PRIZE_MIN = 4_000              # Минимум шекелей на победителя
DAILY_PRIZE_MAX = 15_000             # Максимум шекелей на победителя
DAILY_PRIZE_PER_WINNER = 5_000       # Дефолтный приз (если казна ограничена)
DAILY_INTERVAL_SECONDS = 86400       # Раз в 24ч
DAILY_FIRST_RUN_DELAY = 900          # 15 минут до первого запуска

SURPLUS_DIVIDEND_THRESHOLD = 20_000_000.0  # Порог профицита казны для бонус-дивиденда
DAILY_SURPLUS_DIVIDEND_RATE = 0.001        # +0.1% от профицита сверх 20M ₪ в сутки (~0.7%/нед.)
DAILY_SURPLUS_DIVIDEND_CAP = 150_000       # Жёсткий кап бонус-пула в сутки

NEWBIE_GRANT_AMOUNT = 500            # Шекелей ньюфагу за первые посты
NEWBIE_GRANT_MAX_POSTS = 3           # Грант выдается при posts_count <= этого числа

AUTO_AUCTION_DURATION_SEC = 86400.0  # 24 часа
AUTO_AUCTION_LOTS = [
    ("board_pin", "Закреп треда в /b/", "Ваучер на 24ч в шапке /b/: твой высер висит наверху без подписей, регалий и прочей клоунады", 15_000.0, 1_500.0),
    ("board_pin", "Прайм-закреп под срачи в /b/", "24-часовой ваучер на топ /b/ — чтобы наброс мозолил глаза каждому сычу, а не утонул в параше", 25_000.0, 2_500.0),
    ("board_pin", "Костыль для дохлого треда в /b/", "Ваучер на 24ч закреп в /b/: раз сам не апается — купи внимание у Абу за шекели, чисто анонимно", 35_000.0, 3_500.0),
]


async def fetch_daily_activity_summary(db) -> dict:
    """Collects compact counts of active auctions, market lots, and wanted bounties."""
    summary = {
        "active_auctions": 0,
        "active_market_lots": 0,
        "wanted_count": 0,
        "wanted_bounty_total": 0.0,
    }
    now_ts = time.time()
    try:
        async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Auctions'") as tc:
            if await tc.fetchone():
                async with db.execute(
                    "SELECT COUNT(*) FROM Auctions WHERE status = 'active' AND ends_at > ?",
                    (now_ts,),
                ) as cur:
                    row = await cur.fetchone()
                    summary["active_auctions"] = int(row[0] or 0) if row else 0
    except Exception:
        pass

    try:
        async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='MarketListings'") as tc:
            if await tc.fetchone():
                async with db.execute("SELECT COUNT(*) FROM MarketListings WHERE status = 'active'") as cur:
                    row = await cur.fetchone()
                    summary["active_market_lots"] = int(row[0] or 0) if row else 0
    except Exception:
        pass

    try:
        async with db.execute(
            "SELECT user_id, active_items FROM Users WHERE active_items IS NOT NULL AND active_items LIKE '%wanted_stars%'"
        ) as cur:
            rows = await cur.fetchall()
        seen_wanted: dict[int, float] = {}
        for uid, raw_ai in rows:
            try:
                parsed = json.loads(raw_ai) if isinstance(raw_ai, str) else (raw_ai or {})
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(parsed, dict):
                continue
            stars = int(parsed.get("wanted_stars", 0) or 0)
            if stars >= 1:
                bounty = float(parsed.get("bounty_pool") or parsed.get("bounty") or 0.0)
                seen_wanted[int(uid)] = max(seen_wanted.get(int(uid), 0.0), max(0.0, bounty))
        summary["wanted_count"] = len(seen_wanted)
        summary["wanted_bounty_total"] = round(sum(seen_wanted.values()), 2)
    except Exception:
        pass

    return summary


def _format_activity_footer(activity_summary: Optional[dict] = None) -> str:
    """Formats a compact 3-line 'Сводка движа' footer."""
    s = activity_summary or {}
    auc_cnt = int(s.get("active_auctions", 0) or 0)
    mkt_cnt = int(s.get("active_market_lots", 0) or 0)
    wnt_cnt = int(s.get("wanted_count", 0) or 0)
    wnt_sum = int(round(float(s.get("wanted_bounty_total", 0.0) or 0.0)))
    bounty_part = f" ({wnt_sum:,} ₪)" if wnt_sum > 0 else ""
    return (
        "📊 <b>Сводка движа:</b>\n"
        f"🏛 Аукционы: <b>{auc_cnt}</b> • 🛒 Базар: <b>{mkt_cnt}</b> • 🚨 Розыск: <b>{wnt_cnt}</b>{bounty_part}\n"
        "⚔️ Влетай, не тупи: /duel • /dice • /rr • /rob • /auction"
    )


async def run_daily_economy_housekeeping(db, bots: Optional[dict] = None) -> dict:
    """
    Once-per-day economy maintenance:
    1. Expires stale P2P market listings via market_engine.expire_stale_market_listings().
    2. If zero active auctions exist, seeds 1 rotating lot (15k-35k ₪, 24h) and announces it.
    """
    result = {
        "expired_market": None,
        "seeded_auction_id": None,
        "seeded_lot_title": None,
    }
    try:
        import market_engine
        result["expired_market"] = await market_engine.expire_stale_market_listings(db)
    except Exception as e:
        logger.warning(f"[DailyHousekeeping] expire_stale_market_listings failed: {e}")

    try:
        import whale_economy_engine
        await whale_economy_engine.ensure_auction_schema(db)
        active = await whale_economy_engine.get_active_auctions(db)
        if not active:
            lot_idx = int(time.time() // 86400) % len(AUTO_AUCTION_LOTS)
            lot_type, title, desc, start_price, min_step = AUTO_AUCTION_LOTS[lot_idx]
            auc_id = await whale_economy_engine.create_auction(
                db=db,
                lot_type=lot_type,
                title=title,
                description=desc,
                start_price=start_price,
                min_bid_step=min_step,
                duration_sec=AUTO_AUCTION_DURATION_SEC,
                board_id="b",
            )
            result["seeded_auction_id"] = auc_id
            result["seeded_lot_title"] = title

            target_bot = None
            if bots:
                target_bot = bots.get("b") or next(iter(bots.values()), None)
            if target_bot is not None:
                try:
                    from auction_engine import format_auction_start_announcement
                    from post_processor import process_new_post
                    from shared_state import NewPostParams
                    announce = format_auction_start_announcement(
                        auc_id=auc_id,
                        lot_type=lot_type,
                        title=title,
                        description=desc,
                        start_price=start_price,
                        min_bid_step=min_step,
                        duration_sec=AUTO_AUCTION_DURATION_SEC,
                    )
                    await process_new_post(NewPostParams(
                        bot_instance=target_bot,
                        board_id="b",
                        user_id=0,
                        content={"type": "text", "text": announce, "is_system_message": True, "archive_allowed": True},
                        reply_to_post=None,
                        is_shadow_muted=False,
                        stream="ru",
                    ))
                except Exception as ann_err:
                    logger.warning(f"[DailyHousekeeping] Auto-auction announcement failed: {ann_err}")
    except Exception as e:
        logger.warning(f"[DailyHousekeeping] Auto-auction seeding failed: {e}")

    return result


def calculate_daily_surplus_dividend(abu_fund_total: float) -> int:
    """
    Возвращает суточный бонус-дивиденд из профицита Фонда Абу сверх 20M ₪.
    При казне <= 20M ₪ всегда возвращает 0 (защита малого фонда и совместимость).
    """
    if abu_fund_total <= SURPLUS_DIVIDEND_THRESHOLD:
        return 0
    surplus = float(abu_fund_total) - SURPLUS_DIVIDEND_THRESHOLD
    raw_bonus = int(surplus * DAILY_SURPLUS_DIVIDEND_RATE)
    return max(0, min(raw_bonus, DAILY_SURPLUS_DIVIDEND_CAP))

# ─── Тексты публичных анонсов ──────────────────────────────────────────────────
DAILY_BOARD_TEMPLATES = [
    {
        "title": "🎰 <b>ЕЖЕСУТОЧНЫЙ РАСПИЛ КАЗНЫ ИМ. ВЕЛИКОГО АБУ</b> 🎰",
        "intro": (
            "Здорово, дегенераты! Пока вы просирали очередные сутки в этой цифровой клоаке,\n"
            "бездушный рандомайзер ткнул пальцем в <b>{winner_count}</b> счастливчиков\n"
            "из <b>{pool_size}</b> отбитых шитпостеров.\n\n"
            "Абу отстегнул с яхты свежую порцию шекелей:"
        ),
        "footer": "💡 <i>Завтра снова распил. Хоть 3 высера, хоть 300 — шанс один хрен равный.</i>"
    },
    {
        "title": "💸 <b>ВЕРТОЛЁТНЫЕ ШЕКЕЛИ ОТ КОНТОРЫ «АБУ И СЫНОВЬЯ»</b> 💸",
        "intro": (
            "Подачка с барского плеча над руинами борды.\n"
            "Из <b>{pool_size}</b> анонов, которые сегодня не просто луркали молча, а реально срали в треды,\n"
            "жребий отсыпал <b>{winner_count}</b> везучим ублюдкам:\n"
        ),
        "footer": "💡 <i>Без блата и накрутки: один анон — один билет. Не ной, завтра опять крутим.</i>"
    },
    {
        "title": "🛥️ <b>АБУ ШВЫРЯЕТ ШЕКЕЛИ С ЯХТЫ В ТОЛПУ</b> 🛥️",
        "intro": (
            "Жирный олигарх Абу выполз на палубу с похмелья и ради лулзов\n"
            "поделил крошки с барского стола между <b>{winner_count}</b> работягами из <b>{pool_size}</b>.\n"
            "Ноль кумовства — чистый, сука, рандом:\n"
        ),
        "footer": "💡 <i>Из казны не убудет. Напейсать >2 постов за сутки — и ты снова в очереди за кормом.</i>"
    },
    {
        "title": "🏦 <b>ДНЕВНОЙ ТРАНШ ИЗ ОФФШОРНОГО СЧЁТА АБУСТАНА</b> 🏦",
        "intro": (
            "ОБЭП бухает, налоговая спит — самое время пилить бюджет.\n"
            "Из <b>{pool_size}</b> активных паразитов суточной борды генератор отжал\n"
            "пайку для <b>{winner_count}</b> нуждающихся:\n"
        ),
        "footer": "💡 <i>Бабки уже на балансе. Трать с головой — или слей всё нахуй в /casino, мы не мамка.</i>"
    },
    {
        "title": "🐀 <b>СУТОЧНАЯ ПАЙКА ДЛЯ ЖИТЕЛЕЙ ЦИФРОВЫХ ПОДВАЛОВ</b> 🐀",
        "intro": (
            "Пережил ещё одни сутки на борде и не вскрылся — держи жрачку, нищук.\n"
            "Сегодня из <b>{pool_size}</b> обитателей ямы жребий отсыпал шекелей\n"
            "<b>{winner_count}</b> рандомным анонам:\n"
        ),
        "footer": "💡 <i>Казна чуть похудела, завтра по кругу. Высри больше 2 постов — попадёшь в пул.</i>"
    },
    {
        "title": "🚨 <b>ЭКСТРЕННАЯ ВЫПЛАТА ПОСОБИЙ ПО ДИВАННОЙ БЕЗРАБОТИЦЕ</b> 🚨",
        "intro": (
            "Фиксируем диагноз: ещё 24 часа жизни бездарно въёбано в интернет.\n"
            "Из <b>{pool_size}</b> мазохистов клавиатуры рандом пожалел\n"
            "<b>{winner_count}</b> экземпляров:\n"
        ),
        "footer": "💡 <i>Спамерам хрен на воротник: шансы у всех одинаковые. До завтра, ебланы.</i>"
    },
    {
        "title": "🎪 <b>РОЗЫГРЫШ В ШАПИТО АБУ ПРОДОЛЖАЕТСЯ</b> 🎪",
        "intro": (
            "Цирк не уехал — клоуны остались. Из <b>{pool_size}</b> сегодняшних лудоманов\n"
            "слепой рандом вытянул <b>{winner_count}</b> лауреатов кубка по шитпосту:\n"
        ),
        "footer": "💡 <i>Бабки уплыли избранным. Остальные — обтекайте и постите завтра!</i>"
    },
    {
        "title": "⚰️ <b>СТРАХОВАЯ ВЫПЛАТА ЗА ПРОСРАННЫЕ СУТКИ</b> ⚰️",
        "intro": (
            "Очередной день жизни сгорел в тредах борды. Абу выдаёт на подорожник.\n"
            "Из <b>{pool_size}</b> ежедневных сычей копейка упала <b>{winner_count}</b> анонам:\n"
        ),
        "footer": "💡 <i>Ритуальные шекели на счёте. Завтра ещё один круг этого ада и новый розыгрыш.</i>"
    },
]

DAILY_PM_TEMPLATES = [
    (
        "🎰 <b>ФАРТ ПОВЕРНУЛСЯ НЕ ЖОПОЙ, АНОН!</b> 🎰\n\n"
        "Ежесуточный рандом Фонда Абу выдернул тебя из {pool_size} участников!\n\n"
        "💵 Тебе начислено: <code>+{payout:,} ₪</code>\n"
        "🏆 Ты один из {winner_count} счастливчиков сегодня.\n\n"
        "<i>Трать с умом — или въеби всё в /casino, кого ты обманываешь.</i>\n"
        "Кошелёк: /wallet"
    ),
    (
        "💸 <b>СУТОЧНАЯ ПОДАЧКА ОТ АБУ</b> 💸\n\n"
        "Из {pool_size} активных анонов ты залетел в {winner_count} победителей!\n"
        "Рандом честный — один анон, один билет, без блата.\n\n"
        "💵 Зачислено: <code>+{payout:,} ₪</code>\n\n"
        "<i>Пиши завтра — снова попадёшь в раздачу. /wallet</i>"
    ),
    (
        "🛥️ <b>АБУ КИНУЛ КОСТЬ ИМЕННО ТЕБЕ</b> 🛥️\n\n"
        "Ну, не он — рандом. Из {pool_size} дегенератов выбрал тебя.\n\n"
        "💵 Выплата: <code>+{payout:,} ₪</code>\n"
        "👥 Всего победителей сегодня: {winner_count}\n\n"
        "<i>Заслуженная пайка. Чекай /wallet и бери мут-ган, пора ебашить.</i>"
    ),
    (
        "🏦 <b>ТРАНШ ИЗ КАЗНЫ АБУСТАНА</b> 🏦\n\n"
        "Ежесуточный распил отобрал {winner_count} анонов из {pool_size}.\n"
        "В этот раз наебать систему не понадобилось — ты в списке!\n\n"
        "💵 На счёт упало: <code>+{payout:,} ₪</code>\n\n"
        "<i>Завтра снова крутим. Насри хотя бы 3 поста — и будешь в пуле. /wallet</i>"
    ),
    (
        "🎪 <b>ТЫ ВЫИГРАЛ В ЛОТЕРЕЮ БОРДЫ!</b> 🎪\n\n"
        "Слепой рандом из {pool_size} участников ткнул в {winner_count} анонов.\n"
        "Тебе повезло, сукин сын!\n\n"
        "💵 Шекели зачислены: <code>+{payout:,} ₪</code>\n\n"
        "<i>Проверь /wallet и дуй в /shop, пока карман не прогорел.</i>"
    ),
]

NEWBIE_GRANT_MESSAGES = [
    (
        "🎁 <b>ПОДЪЁМНЫЕ ДЛЯ НОВОБРАНЦА!</b> 🎁\n\n"
        "Ты высрал свои первые посты на борде — Фонд Абу отсыпал тебе на разгон.\n\n"
        "💵 Начислено: <code>+500 ₪</code>\n\n"
        "<i>Хватит на пару приколов в /shop. Добро пожаловать в яму, отсюда не выходят.</i>\n"
        "Кошелёк: /wallet"
    ),
    (
        "🍺 <b>ПЕРВЫЕ ШЕКЕЛИ ДЛЯ ДЕГЕНЕРАТА</b> 🍺\n\n"
        "Заходи, свежее мясо!\n"
        "Фонд Яхты Абу даёт подъёмные новым анонам, чтоб не сдохли от нищеты на входе.\n\n"
        "💵 Твои первые шекели: <code>+500 ₪</code>\n\n"
        "<i>Загляни в /shop — там пушки, броня и прочая херня.\n"
        "Пиши посты — попадёшь в ежесуточный распил!</i>\n"
        "/wallet"
    ),
    (
        "🎰 <b>ГРАНТ НЬЮФАГУ ОТ ФОНДА АБУ</b> 🎰\n\n"
        "Осилил первые посты и не словил пермач — уже достижение.\n"
        "Абу скрипнул зубами и отстегнул приветственный паёк.\n\n"
        "💵 Получи: <code>+500 ₪</code>\n\n"
        "<i>Шитпости каждый день — будешь крутиться в суточной раздаче Фонда.</i>\n"
        "/wallet — посмотреть баланс"
    ),
    (
        "🐀 <b>НАЧАЛЬНАЯ ПАЙКА ДЛЯ НОВОГО ЖИТЕЛЯ ПОДВАЛА</b> 🐀\n\n"
        "Фонд Абу приветствует тебя разовой подачкой.\n"
        "Осваивайся, не ной и не тупи.\n\n"
        "💵 Стартовый капитал: <code>+500 ₪</code>\n\n"
        "<i>В /shop можно затариться стволами, щитом и дебаффами. Добро пожаловать в клоаку!</i>\n"
        "/wallet"
    ),
]


# ─── Newbie Grant ──────────────────────────────────────────────────────────────

async def check_and_grant_newbie_post_bonus(
    user_id: int,
    board_id: str,
    bot: Optional[Bot] = None,
) -> bool:
    """
    Проверяет, нужно ли выдать приветственный грант ньюфагу (500 ₪).
    Вызывается после успешной публикации поста.
    Возвращает True, если грант был выдан.
    """
    if user_id <= 0:
        return False

    try:
        from common.db_pool import get_pool, db_lock, db_transaction
        from common.database import (
            add_user_global_balance,
            record_user_transaction,
            deduct_from_abu_fund,
            get_abu_fund_total,
        )
        try:
            from common.database import create_alert
        except ImportError:
            create_alert = None

        db = await get_pool()

        async with db_lock:
            async with db_transaction(db):
                # 1. Проверяем, не забанен ли пользователь
                async with db.execute(
                    "SELECT status FROM Users WHERE user_id = ? AND status = 'banned'",
                    (user_id,)
                ) as cur:
                    if await cur.fetchone():
                        return False

                # 2. Проверяем, нет ли уже транзакции выдачи гранта (абсолютная защита от дублирования)
                async with db.execute(
                    "SELECT COUNT(*) FROM UserTransactions WHERE user_id = ? AND category = 'newbie_grant'",
                    (user_id,)
                ) as cur:
                    row = await cur.fetchone()
                    if row and int(row[0] or 0) > 0:
                        return False

                # 3. Проверяем active_items по всем записям пользователя
                async with db.execute(
                    "SELECT board_id, active_items FROM Users WHERE user_id = ?",
                    (user_id,)
                ) as cur:
                    user_rows = await cur.fetchall()

                for r in user_rows:
                    raw_items = r[1]
                    if raw_items:
                        try:
                            items_data = json.loads(raw_items)
                            if items_data.get("newbie_abu_grant"):
                                return False
                        except (json.JSONDecodeError, TypeError):
                            pass

                # 4. Проверяем условие ньюфага по числу постов
                async with db.execute(
                    "SELECT SUM(posts_count) FROM Users WHERE user_id = ?",
                    (user_id,)
                ) as cur:
                    p_row = await cur.fetchone()
                    total_posts = int(p_row[0] or 0) if p_row and p_row[0] is not None else 0

                if total_posts > NEWBIE_GRANT_MAX_POSTS:
                    return False

                # 5. Проверяем, хватает ли в Фонде Абу (не даём уйти в минус и не создаём шекели из воздуха)
                fund_total = await get_abu_fund_total(db)
                if fund_total < NEWBIE_GRANT_AMOUNT:
                    logger.warning(
                        f"[NewbieGrant] Abu fund too low ({fund_total:.0f} ₪) for user {user_id}"
                    )
                    return False

                # 6. Атомарно списываем из фонда Абу внутри транзакции
                await deduct_from_abu_fund(db, float(NEWBIE_GRANT_AMOUNT), reason=f"newbie_grant_{user_id}")

                # 7. Выдаём грант на баланс и фиксируем в UserTransactions
                await add_user_global_balance(db, user_id, board_id, float(NEWBIE_GRANT_AMOUNT))
                await record_user_transaction(
                    db=db,
                    user_id=user_id,
                    amount=float(NEWBIE_GRANT_AMOUNT),
                    category="newbie_grant",
                    description="Приветственный грант ньюфагу от Фонда Абу"
                )

                # 8. Выставляем флаг во всех записях Users
                has_current_board = False
                for b_row in user_rows:
                    b_board = b_row[0]
                    if b_board == board_id:
                        has_current_board = True
                    try:
                        ai_dict = json.loads(b_row[1]) if b_row[1] else {}
                    except (json.JSONDecodeError, TypeError):
                        ai_dict = {}
                    ai_dict["newbie_abu_grant"] = True
                    await db.execute(
                        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                        (json.dumps(ai_dict, ensure_ascii=False), user_id, b_board)
                    )

                if not has_current_board:
                    init_items = {"newbie_abu_grant": True}
                    await db.execute(
                        """
                        INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?)
                        ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items
                        """,
                        (user_id, board_id, json.dumps(init_items, ensure_ascii=False))
                    )

        logger.info(f"[NewbieGrant] Granted {NEWBIE_GRANT_AMOUNT} ₪ to newbie {user_id}")

        # Уведомление в ЛС
        if bot is not None:
            pm_text = random.choice(NEWBIE_GRANT_MESSAGES)
            try:
                await bot.send_message(chat_id=user_id, text=pm_text, parse_mode="HTML")
            except Exception as e:
                logger.debug(f"[NewbieGrant] PM failed for {user_id}: {e}")

        # Персистентный алерт в БД (если бот закрыт)
        if create_alert is not None:
            try:
                await create_alert(
                    user_id=user_id,
                    content=(
                        f"🎁 <b>ПОДЪЁМНЫЕ ОТ АБУ:</b> Тебе начислено <b>+{NEWBIE_GRANT_AMOUNT} ₪</b> "
                        f"как новому участнику борды! Проверь /wallet"
                    ),
                    target_board="all"
                )
            except Exception as e:
                logger.debug(f"[NewbieGrant] Alert failed for {user_id}: {e}")

        return True

    except Exception as e:
        logger.error(f"[NewbieGrant] Error for user {user_id}: {e}", exc_info=True)
        return False


# ─── Daily Airdrop ─────────────────────────────────────────────────────────────

async def fetch_daily_qualified_users(db) -> list[int]:
    """
    Возвращает список user_id, написавших > DAILY_MIN_POSTS_QUALIFY постов за последние 24 часа.
    Исключает системные (author_id <= 0), теневые посты и забаненных пользователей.
    """
    since_ts = time.time() - 86400.0
    has_status_col = False
    try:
        async with db.execute("PRAGMA table_info(Users)") as cur:
            cols = [row[1] for row in await cur.fetchall()]
            has_status_col = "status" in cols
    except Exception:
        has_status_col = False

    status_filter = "AND p.author_id NOT IN (SELECT user_id FROM Users WHERE status = 'banned')" if has_status_col else ""

    query = f"""
        SELECT p.author_id
        FROM Posts p
        WHERE p.timestamp >= ?
          AND p.author_id > 0
          AND IFNULL(p.is_shadow, 0) = 0
          {status_filter}
        GROUP BY p.author_id
        HAVING COUNT(*) > ?
    """
    async with db.execute(query, (since_ts, DAILY_MIN_POSTS_QUALIFY)) as cur:
        rows = await cur.fetchall()
    return [int(row[0]) for row in rows if row[0]]


def pick_daily_winners(qualified: list[int], max_count: Optional[int] = None) -> list[int]:
    """
    Выбирает победителей с равными шансами (1 билет на юзера, без учёта числа постов).
    Количество победителей: рандомно от DAILY_WINNER_COUNT_MIN (8) до DAILY_WINNER_COUNT_MAX (20).
    Если квалифицированных меньше минимума — берём всех доступных.
    """
    if not qualified:
        return []
    unique_qualified = list(dict.fromkeys(qualified))
    if not unique_qualified:
        return []
    if max_count is not None:
        target_n = max_count
    else:
        target_n = random.randint(DAILY_WINNER_COUNT_MIN, DAILY_WINNER_COUNT_MAX)
    n = min(len(unique_qualified), target_n)
    n = max(n, min(DAILY_WINNER_COUNT_MIN, len(unique_qualified)))
    return random.sample(unique_qualified, n)


def format_daily_board_announcement(
    winners: list[int],
    pool_size: int,
    payout: int,
    surplus_bonus: int = 0,
    activity_summary: Optional[dict] = None,
) -> str:
    """Формирует публичный анонс аирдропа для тредов /b/ и /thread/."""
    try:
        from common.anon_identity import get_anon_id
        def _hash(uid: int) -> str:
            return get_anon_id(uid, stream="ru")
    except Exception:
        def _hash(uid: int) -> str:
            return f"#{uid % 9999:04d}"

    tmpl = random.choice(DAILY_BOARD_TEMPLATES)
    winner_count = len(winners)
    all_qualified_won = pool_size <= winner_count

    if all_qualified_won:
        intro_text = (
            f"Сегодня в пуле собралось всего <b>{pool_size}</b> активных работяг — "
            f"жребий даже не понадобился.\n"
            f"Абу расчехлил казну и насыпал шекели <b>всем {winner_count} активным работягам</b>:"
        )
        winners_line = f"👥 <b>Победителей:</b> всех {winner_count} активных работяг\n"
    else:
        intro_text = tmpl["intro"].format(winner_count=winner_count, pool_size=pool_size)
        winners_line = f"👥 <b>Победителей:</b> {winner_count} из {pool_size} участников\n"

    lines = [
        tmpl["title"] + "\n",
        intro_text + "\n",
        f"🏦 <b>Приз каждому:</b> <code>{payout:,} ₪</code>",
    ]
    if surplus_bonus > 0:
        lines.append(f"💰 <b>Бонус-дивиденд казны:</b> <code>+{surplus_bonus:,} ₪</code>")
    lines.extend([
        winners_line,
        "🏆 <b>СЧАСТЛИВЧИКИ СЕГОДНЯ:</b>",
    ])

    medal = {1: "🥇", 2: "🥈", 3: "🥉"}
    for i, uid in enumerate(winners, 1):
        icon = medal.get(i, "🎖")
        lines.append(f"{icon} [{_hash(uid)}]: <code>+{payout:,} ₪</code>")

    lines.append("\n" + tmpl["footer"])
    lines.append("\n" + _format_activity_footer(activity_summary))
    return "\n".join(lines)


def format_daily_pm(
    payout: int,
    winner_count: int,
    pool_size: int,
    surplus_bonus_per_winner: int = 0,
) -> str:
    """Личное уведомление победителю."""
    bonus_line = (
        f"💰 В том числе бонус-дивиденд казны: <code>+{surplus_bonus_per_winner:,} ₪</code>\n"
        if surplus_bonus_per_winner > 0
        else ""
    )
    if pool_size <= winner_count:
        return (
            "🎁 <b>СУТОЧНАЯ ВЫПЛАТА ОТ АБУ</b> 🎁\n\n"
            f"Сегодня в пуле было {pool_size} активных участников — "
            f"выплату получили все {winner_count} активных работяг, включая тебя!\n\n"
            f"💵 Зачислено: <code>+{payout:,} ₪</code>\n"
            f"{bonus_line}\n"
            "<i>Пиши посты завтра — снова будешь в пуле. /wallet</i>"
        )
    tmpl = random.choice(DAILY_PM_TEMPLATES)
    rendered = tmpl.format(payout=payout, winner_count=winner_count, pool_size=pool_size)
    if bonus_line:
        rendered = rendered.replace(
            f"<code>+{payout:,} ₪</code>",
            f"<code>+{payout:,} ₪</code>\n{bonus_line.rstrip()}",
            1,
        )
    return rendered


async def execute_daily_airdrop(db, bots: dict) -> dict:
    """
    Полный цикл ежесуточного честного аирдропа.
    Возвращает словарь с результатом.
    """
    from common.db_pool import db_lock, db_transaction
    from common.database import (
        add_user_global_balance,
        record_user_transaction,
        deduct_from_abu_fund,
        get_abu_fund_total,
    )
    try:
        from common.database import create_alert, create_post
    except ImportError:
        create_alert = None
        create_post = None

    now_ts = time.time()

    # ── 1. Защита от двойного запуска (минимум 20-часовое окно) ──────────────────────
    async with db_lock:
        async with db.execute(
            "SELECT value FROM GlobalStats WHERE key = 'last_daily_airdrop_run'"
        ) as cur:
            row = await cur.fetchone()
        last_run_ts = float(row[0]) if row and row[0] else 0.0

    if last_run_ts > 0 and (now_ts - last_run_ts) < (20 * 3600):
        logger.info(f"[DailyAirdrop] Skipped — ran recently at {last_run_ts:.0f}")
        return {"status": "skipped", "reason": "already_ran_recently"}

    # ── 2. Выборка квалифицированных ────────────────────────────────────────
    qualified = await fetch_daily_qualified_users(db)
    if not qualified:
        logger.warning("[DailyAirdrop] No qualified users today.")
        # Обновляем timestamp чтобы не крутиться
        async with db_transaction(db):
            await db.execute(
                "INSERT INTO GlobalStats (key, value) VALUES ('last_daily_airdrop_run', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = ?",
                (str(now_ts), str(now_ts))
            )
        return {"status": "skipped", "reason": "no_qualified_users"}

    # ── 3. Выбор победителей ─────────────────────────────────────────────────
    winners = pick_daily_winners(qualified)
    winner_count = len(winners)
    pool_size = len(qualified)
    # Рандомим базовый приз каждому победителю: от 4 000 до 15 000 ₪ (с шагом 100 ₪)
    base_payout_per_winner = random.randint(DAILY_PRIZE_MIN // 100, DAILY_PRIZE_MAX // 100) * 100
    payout_per_winner = base_payout_per_winner
    bonus_per_winner = 0
    total_payout = winner_count * payout_per_winner

    # ── 4-6. Проверяем казну Абу и начисляем шекели атомарно внутри db_transaction ─
    credited_winners: list[int] = []
    credited_count = 0
    actual_payout = 0.0
    actual_surplus_bonus = 0
    remaining_fund = 0.0

    async with db_lock:
        async with db_transaction(db):
            async with db.execute(
                "SELECT value FROM GlobalStats WHERE key = 'last_daily_airdrop_run'"
            ) as cur:
                row_chk = await cur.fetchone()
            fresh_last_run = float(row_chk[0]) if row_chk and row_chk[0] else 0.0
            if fresh_last_run > 0 and (now_ts - fresh_last_run) < (20 * 3600):
                logger.info(f"[DailyAirdrop] Skipped inside tx — ran recently at {fresh_last_run:.0f}")
                return {"status": "skipped", "reason": "already_ran_recently"}

            current_fund = await get_abu_fund_total(db)
            if current_fund <= 0 or current_fund < winner_count * 100:
                logger.warning(f"[DailyAirdrop] Abu fund critically low ({current_fund:.0f} ₪). Skipping.")
                return {"status": "skipped", "reason": "abu_fund_empty"}

            # Бонус-дивиденд казны при профиците > 20M ₪ (0 для малого фонда)
            surplus_bonus_pool = calculate_daily_surplus_dividend(current_fund)
            bonus_per_winner = (surplus_bonus_pool // winner_count) if (winner_count > 0 and surplus_bonus_pool > 0) else 0
            payout_per_winner = base_payout_per_winner + bonus_per_winner
            total_payout = winner_count * payout_per_winner

            remaining_fund = current_fund
            if current_fund < total_payout:
                # Урезаем приз до 50% от фонда, но не менее 100 ₪ на победителя и не более остатка фонда
                bonus_per_winner = 0
                payout_per_winner = max(100, int((current_fund * 0.5) // winner_count))
                payout_per_winner = min(payout_per_winner, int(current_fund // winner_count))
                total_payout = winner_count * payout_per_winner

            tx_desc = (
                "Ежесуточный аирдроп Фонда Абу (вкл. бонус-дивиденд казны)"
                if bonus_per_winner > 0
                else "Ежесуточный аирдроп Фонда Абу"
            )
            for uid in winners:
                try:
                    await add_user_global_balance(db, uid, "b", float(payout_per_winner))
                    await record_user_transaction(
                        db=db,
                        user_id=uid,
                        amount=float(payout_per_winner),
                        category="daily_airdrop",
                        description=tx_desc
                    )
                    credited_winners.append(uid)
                    credited_count += 1
                except Exception as e:
                    logger.error(f"[DailyAirdrop] Credit failed for {uid}: {e}")

            actual_payout = float(credited_count * payout_per_winner)
            actual_surplus_bonus = bonus_per_winner * credited_count

            if actual_payout > 0 and credited_count > 0:
                # Фиксируем время запуска и списываем из фонда ровно то, что было начислено
                await db.execute(
                    "INSERT INTO GlobalStats (key, value) VALUES ('last_daily_airdrop_run', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = ?",
                    (str(now_ts), str(now_ts))
                )
                remaining_fund = await deduct_from_abu_fund(
                    db, actual_payout, reason="daily_airdrop"
                )

    if credited_count == 0 or actual_payout <= 0:
        logger.warning("[DailyAirdrop] No winners were actually credited (actual_payout=0). Skipping announcement.")
        return {
            "status": "skipped",
            "reason": "no_payout_credited",
            "total_payout": 0.0,
            "winner_count": 0,
            "pool_size": pool_size,
            "payout_per_winner": 0,
            "surplus_bonus": 0,
            "abu_fund_remaining": remaining_fund,
        }

    winners = credited_winners
    winner_count = credited_count
    total_payout = actual_payout

    logger.info(
        f"[DailyAirdrop] Credited {actual_payout:,} ₪ to {credited_count} winners "
        f"(surplus dividend: {actual_surplus_bonus:,} ₪). "
        f"Abu fund remaining: {remaining_fund:,.0f} ₪"
    )

    # ── 7. Публичный анонс в треды ───────────────────────────────────────────
    if create_post is not None:
        activity_summary = None
        try:
            activity_summary = await fetch_daily_activity_summary(db)
        except Exception as sum_err:
            logger.debug(f"[DailyAirdrop] Activity summary failed: {sum_err}")
        announcement_text = format_daily_board_announcement(
            winners=winners,
            pool_size=pool_size,
            payout=payout_per_winner,
            surplus_bonus=actual_surplus_bonus,
            activity_summary=activity_summary,
        )
        fname, fid, img_bytes = "", None, None
        media_type = "text"
        try:
            from banner_manager import get_banner_delivery_payload_async, is_video_banner
            b_bot = (bots.get("b") if bots else None) or (next(iter(bots.values()), None) if isinstance(bots, dict) else None)
            raw_bid = getattr(b_bot, "id", None)
            b_bot_id = raw_bid if isinstance(raw_bid, int) and not isinstance(raw_bid, bool) else None
            fname, fid, img_bytes = await get_banner_delivery_payload_async(category="airdrop", bot_id=b_bot_id)
            if fid or img_bytes:
                media_type = "video" if is_video_banner(fname) else "photo"
        except Exception:
            fname, fid, img_bytes, media_type = "", None, None, "text"

        is_media = media_type in ("photo", "video")
        content = {
            "type": media_type,
            "file_id": fid if is_media else None,
            "image_bytes": img_bytes if is_media else None,
            "banner_filename": fname if is_media else None,
            "caption": announcement_text if is_media else None,
            "text": announcement_text,
            "is_system_message": True,
            "is_sage": True,
            "archive_allowed": True,
        }
        airdrop_kb = None
        try:
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
            airdrop_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="💳 Кошелёк (/wallet)", callback_data="prof_wallet"),
                InlineKeyboardButton(text="🛒 Магазин (/shop)", callback_data="prof_shop"),
                InlineKeyboardButton(text="💰 Экономика", callback_data="help:economy"),
            ]])
        except Exception:
            airdrop_kb = None
        # Публикуем каноничный пост один раз, чтобы избежать дублирования post_num в Posts
        canonical_pnum = await create_post(
            author_id=0,
            board_id="b",
            content=content,
            timestamp=time.time(),
            stream="ru",
        )
        for target_board in ["b", "thread"]:
            try:
                pnum = canonical_pnum
                try:
                    from shared_state import (
                        board_data, enqueue_board_message, storage_lock,
                        state, post_to_messages, messages_storage,
                    )
                    b_users = board_data.get(target_board, {}).get("users", {})
                    active_users = set(b_users.get("active", set())) - set(b_users.get("banned", set()))
                    if pnum and active_users:
                        async with storage_lock:
                            state["post_counter"] = max(state.get("post_counter", 0), pnum)
                            post_to_messages.setdefault(pnum, {})
                            if pnum not in messages_storage:
                                messages_storage[pnum] = {
                                    "board_id": "b",
                                    "author_id": 0,
                                    "content": content,
                                    "timestamp": time.time(),
                                }
                        enqueue_payload = {
                            "recipients": active_users,
                            "board_id": target_board,
                            "post_num": pnum,
                            "author_id": 0,
                            "author_name": "Абу",
                            "content": content,
                            "reply_to": None,
                            "is_op": False,
                        }
                        if airdrop_kb is not None:
                            enqueue_payload["keyboard"] = airdrop_kb
                        await enqueue_board_message(target_board, enqueue_payload)
                    if pnum:
                        try:
                            from archive_manager import _forward_post_to_realtime_archive
                            from common.task_manager import spawn_task
                            from shared_state import GLOBAL_BOTS
                            target_bot = (
                                (bots.get(target_board) if bots else None)
                                or (GLOBAL_BOTS.get(target_board) if GLOBAL_BOTS else None)
                                or (bots.get("b") if bots else None)
                            )
                            if target_bot:
                                spawn_task(_forward_post_to_realtime_archive(
                                    bot_instance=target_bot,
                                    board_id=target_board,
                                    post_num=pnum,
                                    content=content,
                                    is_shadow_muted=False,
                                ))
                        except Exception as arc_err:
                            logger.warning(f"[DailyAirdrop] Archive forward failed: {arc_err}")
                except Exception as bc_err:
                    logger.warning(f"[DailyAirdrop] Board broadcast failed for {target_board}: {bc_err}")
            except Exception as post_err:
                logger.error(f"[DailyAirdrop] Announcement post failed for {target_board}: {post_err}")

    # ── 8. ЛС победителям ────────────────────────────────────────────────────
    active_bots_list = list(bots.values()) if bots else []

    async def _send_pm_and_alerts():
        for uid in winners:
            pm_text = format_daily_pm(
                payout=payout_per_winner,
                winner_count=winner_count,
                pool_size=pool_size,
                surplus_bonus_per_winner=bonus_per_winner,
            )
            # ЛС через первого доступного бота
            for b in active_bots_list:
                try:
                    await b.send_message(chat_id=uid, text=pm_text, parse_mode="HTML")
                    break
                except Exception:
                    continue
            # Персистентный алерт в БД
            if create_alert is not None:
                try:
                    await create_alert(
                        user_id=uid,
                        content=(
                            f"💰 <b>ЕЖЕСУТОЧНЫЙ АИРДРОП:</b> Тебе начислено "
                            f"<b>+{payout_per_winner:,} ₪</b> из Фонда Абу! "
                            f"Ты один из {winner_count} победителей. /wallet"
                        ),
                        target_board="all",
                    )
                except Exception as ae:
                    logger.debug(f"[DailyAirdrop] Alert failed for {uid}: {ae}")
            await asyncio.sleep(0.05)

    if active_bots_list:
        from common.task_manager import spawn_task
        spawn_task(_send_pm_and_alerts())

    return {
        "status": "success",
        "total_payout": total_payout,
        "winner_count": winner_count,
        "pool_size": pool_size,
        "payout_per_winner": payout_per_winner,
        "surplus_bonus": actual_surplus_bonus,
        "abu_fund_remaining": remaining_fund,
    }


# ─── Background loop ───────────────────────────────────────────────────────────

async def daily_airdrop_loop(bots: dict) -> None:
    """
    Фоновый воркер ежесуточного аирдропа.
    - Первый запуск: через 15 минут после старта.
    - Далее: каждые 24ч от последнего запуска.
    """
    from common.db_pool import get_pool, db_lock

    await asyncio.sleep(30)  # Прогрев при старте бота

    while True:
        try:
            db = await get_pool()
            now_ts = time.time()

            async with db_lock:
                async with db.execute(
                    "SELECT value FROM GlobalStats WHERE key = 'last_daily_airdrop_run'"
                ) as cur:
                    row = await cur.fetchone()
                last_run_ts = float(row[0]) if row and row[0] else 0.0

            if last_run_ts <= 0:
                sleep_sec = float(DAILY_FIRST_RUN_DELAY)
                target_dt = datetime.fromtimestamp(now_ts + sleep_sec, tz=MSK)
                print(
                    f"🎁 [DailyAirdrop] Первый запуск через 15 минут "
                    f"({target_dt.strftime('%Y-%m-%d %H:%M:%S')} MSK)"
                )
            else:
                next_run_ts = last_run_ts + DAILY_INTERVAL_SECONDS
                sleep_sec = max(0.0, next_run_ts - now_ts)
                target_dt = datetime.fromtimestamp(next_run_ts, tz=MSK)
                print(
                    f"🎁 [DailyAirdrop] Следующий аирдроп: "
                    f"{target_dt.strftime('%Y-%m-%d %H:%M:%S')} MSK "
                    f"(через {sleep_sec / 3600:.1f} ч)"
                )

            if sleep_sec > 0:
                await asyncio.sleep(sleep_sec)

            print("🎁 [DailyAirdrop] Запуск ежесуточного аирдропа...")
            result = await execute_daily_airdrop(db, bots)
            print(f"🎁 [DailyAirdrop] Результат: {result}")

            try:
                hk_res = await run_daily_economy_housekeeping(db, bots)
                print(f"🏛 [DailyHousekeeping] Результат: {hk_res}")
            except Exception as hk_err:
                logger.warning(f"[DailyHousekeeping] Error: {hk_err}")

            await asyncio.sleep(300)  # 5-минутный буфер после раздачи

        except Exception as e:
            logger.error(f"[DailyAirdrop] Loop error: {e}", exc_info=True)
            await asyncio.sleep(60)
