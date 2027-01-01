# -*- coding: utf-8 -*-
"""
weekly_airdrop_engine.py — Еженедельный пропорциональный аирдроп активным анонам.

- При первом запуске: стартует СЕГОДНЯ ровно через 15 минут (900 сек).
- В дальнейшем: регулярная рассылка строго раз в неделю (каждые 7 дней).
- Подсчитывает активность всех авторов за последние 7 дней (таблица Posts).
- Формирует призовой фонд: базовый минимум (200 000 ₪) + 30 ₪ за каждый созданный пост недели (~500k ₪ при 10k постов).
- Распределяет шекели пропорционально активности по сублинейной степенной формуле (posts ** 0.65)
  с верхним капом не более 15% в одни руки (защита от монополизации фонда 1-2 гипер-спамерами).
- Атомарно начисляет шекели через add_user_global_balance и пишет проводку в UserTransactions.
- Публикует черный циничный анонс в треды /b/ и /thread/, а также рассылает личные уведомления в ЛС.
"""

import asyncio
import logging
import random
import time
from datetime import datetime, timezone, timedelta

from aiogram import Bot

logger = logging.getLogger("weekly_airdrop")

MSK = timezone(timedelta(hours=3))

# Конфигурация экономики аирдропа
MIN_WEEKLY_POOL = 200_000.0      # Минимальный гарантированный фонд недели в шекелях
MAX_WEEKLY_POOL = 2_500_000.0    # Разумный верхний кап базового пула недели (защита от опустошения)
ABU_FUND_SHARE_RATE = 0.06       # Динамическая доля из Казны Яхты Абу (6%, диапазон 5-8%)
POST_BONUS_RATE = 30.0           # Дополнительно шекелей в пул за каждый пост недели (~500k при 10k постов)
MIN_POSTS_REQUIRED = 3           # Минимальный порог постов за неделю для участия
POWER_EXPONENT = 0.65            # Сублинейный коэффициент сглаживания (Diminishing returns)
MAX_USER_SHARE = 0.15            # Максимум 15% пула в одни руки
WEEKLY_INTERVAL_SECONDS = 7 * 86400  # 7 суток между регулярными рассылками (раз в неделю)

SURPLUS_DIVIDEND_THRESHOLD = 20_000_000.0   # Порог профицита казны для бонус-дивиденда
WEEKLY_SURPLUS_DIVIDEND_RATE = 0.01         # +1% от профицита сверх 20M ₪ в неделю
WEEKLY_SURPLUS_DIVIDEND_CAP = 1_500_000.0   # Жёсткий кап бонус-пула в неделю


def calculate_weekly_surplus_dividend(abu_fund_total: float) -> float:
    """
    Возвращает недельный бонус-дивиденд из профицита Фонда Абу сверх 20M ₪.
    При казне <= 20M ₪ всегда возвращает 0.0 (защита малого фонда и совместимость).
    """
    if abu_fund_total <= SURPLUS_DIVIDEND_THRESHOLD:
        return 0.0
    surplus = float(abu_fund_total) - SURPLUS_DIVIDEND_THRESHOLD
    raw_bonus = round(surplus * WEEKLY_SURPLUS_DIVIDEND_RATE, 2)
    return max(0.0, min(raw_bonus, WEEKLY_SURPLUS_DIVIDEND_CAP))


def get_seconds_until_next_weekly_run(last_run_ts: float, now_ts: float) -> tuple[datetime, float]:
    """
    Рассчитывает время следующей еженедельной раздачи:
    - Если раздачи еще ни разу не было (last_run_ts <= 0) — назначается СЕГОДНЯ через 15 минут (900 сек).
    - Если раздача уже была — строго через 7 суток (WEEKLY_INTERVAL_SECONDS) от последней.
    """
    if last_run_ts <= 0:
        target_ts = now_ts + 900.0
        return datetime.fromtimestamp(target_ts, tz=MSK), 900.0

    next_run_ts = last_run_ts + WEEKLY_INTERVAL_SECONDS
    sleep_seconds = max(0.0, next_run_ts - now_ts)
    target_dt = datetime.fromtimestamp(next_run_ts, tz=MSK)
    return target_dt, sleep_seconds


def seconds_until_next_sunday_2100(now_msk: datetime) -> tuple[datetime, float]:
    """Вспомогательная функция обратной совместимости."""
    days_ahead = 6 - now_msk.weekday()
    if days_ahead < 0 or (days_ahead == 0 and (now_msk.hour > 21 or (now_msk.hour == 21 and now_msk.minute >= 0))):
        days_ahead += 7
    target_time = (now_msk + timedelta(days=days_ahead)).replace(
        hour=21, minute=0, second=0, microsecond=0
    )
    sleep_seconds = max(1.0, (target_time - now_msk).total_seconds())
    return target_time, sleep_seconds


async def fetch_weekly_contributors(db, days: int = 7, min_posts: int = MIN_POSTS_REQUIRED) -> list[dict]:
    """
    Извлекает из базы список авторов за последние `days` дней с числом постов >= `min_posts`.
    Исключает системные аккаунты (author_id <= 0) и теневые посты.
    """
    since_ts = time.time() - (days * 86400)
    has_status_col = False
    has_iso_col = False
    try:
        async with db.execute("PRAGMA table_info(Users)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
            has_status_col = "status" in cols
            has_iso_col = "is_isolated" in cols
    except Exception:
        has_status_col = False
        has_iso_col = False

    status_filter = "AND p.author_id NOT IN (SELECT user_id FROM Users WHERE status = 'banned')" if has_status_col else ""
    iso_expr = (
        "COALESCE((SELECT MAX(COALESCE(u_iso.is_isolated, 0)) FROM Users u_iso WHERE u_iso.user_id = p.author_id), 0) AS is_isolated"
        if has_iso_col
        else "0 AS is_isolated"
    )

    query = f"""
        SELECT
            p.author_id,
            COUNT(*) as total_posts,
            SUM(CASE WHEN p.content LIKE '%file_id%' OR p.content LIKE '%photo%' OR p.content LIKE '%video%' THEN 1 ELSE 0 END) as media_posts,
            {iso_expr}
        FROM Posts p
        WHERE p.timestamp >= ?
          AND p.author_id > 0
          AND IFNULL(p.is_shadow, 0) = 0
          {status_filter}
        GROUP BY p.author_id
        HAVING total_posts >= ?
        ORDER BY total_posts DESC
    """
    results = []
    async with db.execute(query, (since_ts, min_posts)) as cur:
        rows = await cur.fetchall()
        for row in rows:
            results.append({
                "user_id": int(row[0]),
                "posts_count": int(row[1]),
                "media_count": int(row[2] or 0),
                "is_isolated": bool(row[3] if len(row) > 3 else 0),
            })
    return results


def calculate_weekly_pool(
    total_posts_week: int,
    abu_fund_total: float = 0.0,
    include_surplus_dividend: bool = False,
) -> float:
    """
    Рассчитывает суммарный размер недельного пула шекелей:
    - Базовый фонд динамически масштабируется от Казны Яхты Абу (ABU_FUND_SHARE_RATE = 6%, в диапазоне 5-8%).
    - Добавляет активность авторов (POST_BONUS_RATE = 30 ₪ за каждый пост недели).
    - Гарантирует минимальный порог MIN_WEEKLY_POOL = 200_000 ₪.
    - Ограничен разумным капом MAX_WEEKLY_POOL = 2_500_000 ₪, чтобы фонд возвращал шекели анонам,
      замедляя рост казны Абу, но не опустошая её залпом.
    - При include_surplus_dividend=True добавляет ограниченный бонус-дивиденд профицита (> 20M ₪).
    """
    post_bonus = max(0, total_posts_week) * POST_BONUS_RATE
    fund_component = max(0.0, abu_fund_total) * ABU_FUND_SHARE_RATE if abu_fund_total > 0 else 0.0
    raw_pool = max(MIN_WEEKLY_POOL, fund_component) + post_bonus
    pool = min(raw_pool, MAX_WEEKLY_POOL)
    if include_surplus_dividend:
        pool += calculate_weekly_surplus_dividend(abu_fund_total)
    return round(pool, 2)


def compute_airdrop_allocations(
    contributors: list[dict],
    total_pool: float,
    exponent: float = POWER_EXPONENT,
    max_share: float = MAX_USER_SHARE
) -> list[dict]:
    """
    Распределяет total_pool между contributors пропорционально (posts_count ** exponent)
    с ограничением доли одного участника не более max_share.
    Возвращает дополненный список contributors с полями 'weight', 'payout', 'share_pct'.
    """
    if not contributors or total_pool <= 0:
        return []

    # 1. Считаем базовые веса по сублинейной формуле
    weights = []
    for c in contributors:
        w = float(c["posts_count"]) ** exponent
        weights.append(w)

    total_weight = sum(weights)
    if total_weight <= 0:
        return []

    max_payout_per_user = round(total_pool * max_share, 2)
    allocations = []
    remaining_pool = total_pool
    remaining_weights = total_weight
    unconstrained_indices = set(range(len(contributors)))

    # Итеративное применение капа (до 5 итераций на случай каскадного насыщения)
    payouts = [0.0] * len(contributors)
    for _ in range(5):
        capped_this_round = False
        for idx in list(unconstrained_indices):
            share = (weights[idx] / remaining_weights) if remaining_weights > 0 else 0
            tentative = share * remaining_pool
            if tentative >= max_payout_per_user:
                payouts[idx] = max_payout_per_user
                remaining_pool -= max_payout_per_user
                remaining_weights -= weights[idx]
                unconstrained_indices.remove(idx)
                capped_this_round = True
        if not capped_this_round or remaining_weights <= 0:
            break

    # Распределяем оставшийся пул среди не упершихся в кап
    if remaining_weights > 0 and unconstrained_indices:
        for idx in unconstrained_indices:
            share = weights[idx] / remaining_weights
            payouts[idx] = round(share * remaining_pool, 2)

    # Нормализация округления
    sum_allocated = sum(payouts)
    diff = round(total_pool - sum_allocated, 2)
    if abs(diff) > 0 and contributors:
        target_idx = next(iter(unconstrained_indices)) if unconstrained_indices else 0
        payouts[target_idx] = round(payouts[target_idx] + diff, 2)

    for i, c in enumerate(contributors):
        p = max(1.0, round(payouts[i], 0))  # Выплата в целых шекелях, минимум 1 ₪
        allocations.append({
            "user_id": c["user_id"],
            "posts_count": c["posts_count"],
            "media_count": c.get("media_count", 0),
            "is_isolated": bool(c.get("is_isolated", False)),
            "payout": int(p),
            "share_pct": round((p / total_pool) * 100, 2),
        })

    # Сортировка по размеру выплаты
    allocations.sort(key=lambda x: x["payout"], reverse=True)
    return allocations


# -----------------------------------------------------------------------------
# Черный юмор и ебанутые фразочки Абустана
# -----------------------------------------------------------------------------

AIRDROP_BOARD_TEMPLATES = [
    {
        "title": "💸 <b>ПОСОБИЕ ПО БЕЗРАБОТИЦЕ И ШИТПОСТИНГУ АБУСТАНА</b> 💸",
        "intro": (
            "Товарищи дегенераты, омежки и ноулайферы!\n"
            "Вы успешно проебали очередные 7 дней своей никчемной жизни, высрав <b>{total_posts_week:,}</b> постов в треды "
            "вместо того, чтобы найти работу, завести бабу или хотя бы помыться.\n\n"
            "Абу сжалился над вашим экзистенциальным убожеством и производит еженедельную инъекцию казенных шекелей из Фонда Яхты!"
        ),
        "footer": "💡 <i>Шекели упали на счета. Бегом в /shop скупать мут-ганы и сводить счеты с обидчиками. Чем больше срёте — тем жирнее куш!</i>"
    },
    {
        "title": "💉 <b>ВЕРТОЛЕТНЫЕ ШЕКЕЛИ ИЗ ПСИХДИСПАНСЕРА ТГАЧА</b> 💉",
        "intro": (
            "Срочное обращение главврача дурдома!\n"
            "За прошедшие 7 дней в палатах зафиксировано <b>{total_posts_week:,}</b> приступов шизофазии, вайпов и параноидального бреда.\n\n"
            "Фармацевтический комитет выделил стимулирующую субсидию на покупку галоперидола и пива для самых буйных пациентов:"
        ),
        "footer": "💡 <i>Казна выплатила всё до копейки. Если недоволен — пиздуй на завод (/work) или крути рулетку в казино.</i>"
    },
    {
        "title": "🏦 <b>РОСПИЛ КАЗНЫ ИМЕНИ ВЕЛИКОГО АБУ</b> 🏦",
        "intro": (
            "Пока за окном рушится ракный мир, наши диванные войска напердели в /b/ целых <b>{total_posts_week:,}</b> постов.\n\n"
            "ОБЭП закрыл глаза, налоговая получила откат, и мы расчехляем печатный станок шекелей для ударников клавиатурного станка:"
        ),
        "footer": "💡 <i>Шекели на балансах. Иди в /shop, купи заточку (/rob) и ограбь соседа, пока он спит.</i>"
    },
    {
        "title": "⚰️ <b>ЕЖЕНЕДЕЛЬНЫЕ ДИВИДЕНДЫ ИЗ ЦИФРОВОГО МОРГА</b> ⚰️",
        "intro": (
            "Неделя подошла к концу, а ты всё ещё сидишь перед монитором в тёмной комнате.\n"
            "За 7 дней коллективный разум сычей выдал <b>{total_posts_week:,}</b> криков о помощи и токсичных высеров.\n\n"
            "За верность борде и абсолютную социальную смерть администрация отсыпает пособие на выживание:"
        ),
        "footer": "💡 <i>Деньги в кармане. Не проеби всё в рулетку за 5 минут, хотя кого мы обманываем...</i>"
    },
    {
        "title": "🍺 <b>ПРЕМИЯ ИМЕНИ БАЛТИКИ ДЕВЯТКИ И ПАЛЁНОЙ ВОДКИ</b> 🍺",
        "intro": (
            "Трудящиеся диванов и ветераны клавиатурных баталий!\n"
            "За неделю в атмосферу борды выброшено <b>{total_posts_week:,}</b> кубометров отборного словесного навоза.\n\n"
            "Профсоюз сычей постановил: выдать компенсацию за вредность на жидкое топливо и сухарики «Три Корочки»:"
        ),
        "footer": "💡 <i>Шекели зачислены. План на вечер: Балтика 9, параша в тредах и полный слив в казино.</i>"
    },
    {
        "title": "🐀 <b>ГУМАНИТАРНАЯ ПОМОЩЬ ИЗ КАНАЛИЗАЦИИ БОРДЫ</b> 🐀",
        "intro": (
            "Внимание жителям подвалов, чердаков и съёмных однушек!\n"
            "Пока вы жевали холодные макароны, счётчик накрутил <b>{total_posts_week:,}</b> постов в общую копилку безумия.\n\n"
            "Абу вытряхнул коврики своей яхты и с барского плеча скинул крошки со стола в ваши дырявые карманы:"
        ),
        "footer": "💡 <i>Распил окончен. Если не хватило на шапочку из фольги — иди батрачить на бутылки (/work).</i>"
    },
    {
        "title": "🚨 <b>МАТЕРИАЛЬНАЯ ПОМОЩЬ ЖЕРТВАМ СОБСТВЕННОЙ ТУПОСТИ</b> 🚨",
        "intro": (
            "Сводка МЧС Тгача: за отчётный период зарегистрировано <b>{total_posts_week:,}</b> случаев острой деградации личности.\n\n"
            "Чтобы пациенты окончательно не вышли в окно, фонд поддержки клинических задротов выделяет пайки шекелей:"
        ),
        "footer": "💡 <i>Казна опустела, но Абу ещё заработает на ваших налогах. Тратьте с умом (то есть спустите в /roulette).</i>"
    },
    {
        "title": "🎪 <b>ЗАРПЛАТА АРТИСТАМ ПОГОРЕЛОГО ЦИРКА</b> 🎪",
        "intro": (
            "Занавес падает! За 7 суток клоунады вы накукарекали <b>{total_posts_week:,}</b> сообщений.\n\n"
            "Администрация высоко ценит цирк уродов и выдаёт гонорары главным шутам и акробатам треда:"
        ),
        "footer": "💡 <i>Гонорары в кошельках. Кто недоволен — вызывайте ОМОН на соседа через /shop!</i>"
    },
    {
        "title": "🛰️ <b>СУБСИДИИ ОТ ТАЙНОГО МАСОНСКОГО ПРАВИТЕЛЬСТВА</b> 🛰️",
        "intro": (
            "ZOG и рептилоиды проанализировали <b>{total_posts_week:,}</b> перехваченных сигналов из палаты.\n\n"
            "Уровень послушания и шизофрении признан образцовым. Гранты на шапочки из фольги одобрены:"
        ),
        "footer": "💡 <i>Транш прошёл через крипто-мосты Абу. Следите за небом и не забывайте обновлять фольгу на башке.</i>"
    },
    {
        "title": "🪓 <b>РАСКУЛАЧИВАНИЕ КАЗНЫ В ПОЛЬЗУ НИЩУКОВ</b> 🪓",
        "intro": (
            "Народный бунт отменяется! Чтобы толпа не спалила серверную Hetzner, сгенерировав <b>{total_posts_week:,}</b> воплей,\n\n"
            "Абу открыл запасной сейф и швырнул пачки шекелей прямо в голодную толпу:"
        ),
        "footer": "💡 <i>Хватай шекели и беги в /shop, пока другие сычи не отжали заточной!</i>"
    },
    {
        "title": "🛸 <b>ВЫПЛАТЫ ПОДОПЫТНЫМ С СЕКРЕТНОЙ БАЗЫ</b> 🛸",
        "intro": (
            "Очередная фаза нейро-эксперимента завершена: <b>{total_posts_week:,}</b> импульсов зафиксировано энцефалографом.\n\n"
            "Выжившим после недельного воздействия облучателей полагается компенсация шекелями:"
        ),
        "footer": "💡 <i>Средства на балансе. Таблетки отпустили? Заходи на новый круг шитпоста.</i>"
    },
    {
        "title": "🎰 <b>ОТКАТ ОТ КАЗИНО ИМЕНИ ТОВАРИЩА СЫЧА</b> 🎰",
        "intro": (
            "Недельный круг лудомании замкнулся. Вы слили всё, высрали <b>{total_posts_week:,}</b> жалоб в треды,\n\n"
            "и теперь казино возвращает вам гроши, чтобы вы вернулись и проиграли их снова:"
        ),
        "footer": "💡 <i>Кешбэк получен. Прокрути в /casino, залетай на /bet (тотализатор), /court (суд) или /battle (войс-баттл)!</i>"
    }
]

RANK_TITLES = {
    1: "👑 <b>ГЛАВНЫЙ СЫЧ ВСЕЛЕННОЙ</b> <i>(абсолютный ноулайфер недели)</i>",
    2: "🥈 <b>СЕРЕБРЯНЫЙ ШИТПОСТЕР</b> <i>(клавиатура уже дымится)</i>",
    3: "🥉 <b>ПОЧЕТНЫЙ ШИЗОИД</b> <i>(третье место в палате)</i>",
    4: "🎖 <i>Ударник клавиатурного станка</i>",
    5: "🎖 <i>Мастер спорта по диванным боям</i>",
    6: "🎖 <i>Штатный генератор подливы</i>",
    7: "🎖 <i>Сыч на удаленке</i>",
    8: "🎖 <i>Агент диванных войск</i>",
    9: "🎖 <i>Претендент на путевку в ПНД</i>",
    10: "🎖 <i>Замыкающий палаты №6</i>",
    11: "🎖 <i>Пациент дневного стационара</i>",
    12: "🎖 <i>Почётный дегустатор Доширака</i>",
    13: "🎖 <i>Старший специалист по пустой таре</i>",
    14: "🎖 <i>Заслуженный вайпер на пенсии</i>",
    15: "🎖 <i>Гроза ночных перекатов</i>",
    16: "🎖 <i>Дрочила третьей категории</i>",
    17: "🎖 <i>Хранитель прокисшего борща</i>",
    18: "🎖 <i>Инвалид умственного труда</i>",
    19: "🎖 <i>Телевизионный эксперт по всем вопросам</i>",
    20: "🎖 <i>Жертва токсичных испарений треда</i>",
    21: "🎖 <i>Смотритель параши первой статьи</i>",
    22: "🎖 <i>Мамкин оппозиционер на горшке</i>",
    23: "🎖 <i>Адепт баллонного Жигулёвского</i>",
    24: "🎖 <i>Кандидат в почётные сычи</i>",
    25: "🎖 <i>Младший научный сотрудник дурдома</i>",
}

AIRDROP_PM_TEMPLATES = [
    (
        "💊 <b>ПОСОБИЕ НА ГАЛОПЕРИДОЛ НАЧИСЛЕНО!</b> 💊\n\n"
        "Товарищ анон! ПНД и Абу высоко ценят твой непрерывный бред.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Твой вклад в безумие за 7 дней: <b>{posts_count}</b> постов\n"
        "🏅 Место в палате: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Капнуло на сберкнижку: +<code>{payout:,} ₪</code>\n\n"
        "<i>Бегом в /shop закупать Мут-Ган или Заточку, пока инфляция не сожрала!</i>\n"
        "Проверить баланс: /wallet"
    ),
    (
        "🍕 <b>СТИМУЛ-ЧЕК НА ПИВО И ДОШИРАК</b> 🍕\n\n"
        "Абу посмотрел на твои <b>{posts_count}</b> постов и пустил скупую слезу.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Активность за неделю: <b>{posts_count}</b> постов\n"
        "🏅 Ранг среди сычей: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Выплата за деградацию: +<code>{payout:,} ₪</code>\n\n"
        "<i>Не благодари. Можешь слить всё в казино или вызвать Пативэн неугодным: /shop</i>\n"
        "Кошелек: /wallet"
    ),
    (
        "☠️ <b>КОМПЕНСАЦИЯ ЗА УБИТУЮ МОЛОДОСТЬ</b> ☠️\n\n"
        "Ты потратил ещё одну неделю своей бесценной жизни на Тгач.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Настрочил: <b>{posts_count}</b> высеров\n"
        "🏅 Место на социальном дне: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Компенсация за деградацию: +<code>{payout:,} ₪</code>\n\n"
        "<i>Иди приоденься в бутике /wardrobe или купи шапочку из фольги в /shop!</i>\n"
        "Проверить заначку: /wallet"
    ),
    (
        "🚔 <b>ГОНОРАР ОТ ТОВАРИЩА МАЙОРА</b> 🚔\n\n"
        "За добросовестное засорение каналов связи (<b>{posts_count}</b> постов) тебе выписан закрытый чек.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Зафиксировано сигналов: <b>{posts_count}</b>\n"
        "🏅 Твой номер в личном деле: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Выручка осведомителя: +<code>{payout:,} ₪</code>\n\n"
        "<i>Трать аккуратно, чтобы не привлечь внимание ОБЭПа: /shop</i>\n"
        "Баланс: /wallet"
    ),
    (
        "🍺 <b>СУБСИДИЯ НА ОПОХМЕЛ И СУХАРИКИ</b> 🍺\n\n"
        "Сычский профсоюз перевёл тебе получку за <b>{posts_count}</b> ударных сообщений!\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Настукано пальцами: <b>{posts_count}</b> постов\n"
        "🏅 Позиция в пивной очереди: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Налито шекелей: +<code>{payout:,} ₪</code>\n\n"
        "<i>Хватит на пару баллонов крепкого и пачку Примы. Отдыхай, работяга!</i>\n"
        "Заглянуть в карман: /wallet"
    ),
    (
        "🐀 <b>ПОСОБИЕ КАНАЛИЗАЦИОННОМУ ЖИТЕЛЮ</b> 🐀\n\n"
        "Из сточных вод треда выловлен твой недельный улов из <b>{posts_count}</b> сообщений.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Загрязнение треда: <b>{posts_count}</b> шт.\n"
        "🏅 Глубина твоего днища: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Выплачено за вредность: +<code>{payout:,} ₪</code>\n\n"
        "<i>Купи кусок мыла и аминазин в /shop, пока не зарос мхом!</i>\n"
        "Твой сейф: /wallet"
    ),
    (
        "🚨 <b>ГРАНТ НА ЛЕЧЕНИЕ ДИВАННОЙ БОЛЕЗНИ</b> 🚨\n\n"
        "Ты не вставал с продавленного дивана всю неделю и высрал <b>{posts_count}</b> постов.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Просижено часов: 168 (постов: <b>{posts_count}</b>)\n"
        "🏅 Место на доске позора: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Больничный лист оплачен: +<code>{payout:,} ₪</code>\n\n"
        "<i>Рекомендуется потратить на Заточку (/rob) и пойти грабить соседей!</i>\n"
        "Счёт: /wallet"
    ),
    (
        "🛸 <b>КОМПЕНСАЦИЯ ЗА ЗОНДИРОВАНИЕ РАЗУМА</b> 🛸\n\n"
        "Инопланетные кураторы борды зафиксировали <b>{posts_count}</b> твоих мыслеформ.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Психо-активность: <b>{posts_count}</b> всплесков\n"
        "🏅 Номер подопытного: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Выплата от аннунаков: +<code>{payout:,} ₪</code>\n\n"
        "<i>Срочно надень Шапочку из фольги в /shop, пока они не вернулись!</i>\n"
        "Баланс: /wallet"
    ),
    (
        "🎪 <b>ГОНОРАР ШТАТНОМУ КЛОУНУ ТРЕДА</b> 🎪\n\n"
        "Твой цирк из <b>{posts_count}</b> постов собрал бурные аплодисменты санитаров.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Спектаклей сыграно: <b>{posts_count}</b>\n"
        "🏅 Место на цирковой арене: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Монеты в твою шляпу: +<code>{payout:,} ₪</code>\n\n"
        "<i>Купи Мут-Ган в /shop и заткни зрителей, которые кричат 'буу'!</i>\n"
        "Кошелек: /wallet"
    ),
    (
        "🪦 <b>СТРАХОВКА ЗА УТРАТУ ЧЕЛОВЕЧЕСКОГО ОБЛИКА</b> 🪦\n\n"
        "Ты окончательно слился с монитором, оставив <b>{posts_count}</b> следов в вечности.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Симптомов разложения: <b>{posts_count}</b>\n"
        "🏅 Очередь на кладбище мемов: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Ритуальные шекели: +<code>{payout:,} ₪</code>\n\n"
        "<i>Спусти всё в рулетку или купи кейс китов в /shop!</i>\n"
        "Проверить баланс: /wallet"
    ),
    (
        "🎰 <b>ПОДАЧКА ОТ КАЗИННОГО БАРОНА</b> 🎰\n\n"
        "Абу вернул тебе крохи от проигранного за твои <b>{posts_count}</b> постов.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Попыток доказать, что не лох: <b>{posts_count}</b>\n"
        "🏅 Ранг среди лудоманов: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Фишки на новый круг: +<code>{payout:,} ₪</code>\n\n"
        "<i>Мы оба знаем, что через 10 минут ты всё сольёшь в /dice_duel, /rroulette или /bet.</i>\n"
        "Кошелек: /wallet"
    ),
    (
        "🥪 <b>ПАЁК ЗА ВЫЖИВАНИЕ В ТОКСИЧНОЙ СРЕДЕ</b> 🥪\n\n"
        "Ты вдохнул радиацию <b>{posts_count}</b> постов и не захлебнулся собственной желчью.\n\n"
        "👤 Твой анон-хеш: [<code>{anon_hash}</code>]\n"
        "📊 Выдержано токсичности: <b>{posts_count}</b> бёрстов\n"
        "🏅 Стойкость омежки: <b>#{rank}</b> из {total_recipients}\n"
        "💵 Молоко за вредность (в шекелях): +<code>{payout:,} ₪</code>\n\n"
        "<i>Иди в /shop, возьми перцовый баллончик для самообороны от грабителей!</i>\n"
        "Проверить заначку: /wallet"
    )
]


def format_airdrop_board_announcement(
    total_pool: float,
    total_recipients: int,
    total_posts_week: int,
    top_allocations: list[dict],
    remaining_fund: float = 0.0,
    surplus_bonus: float = 0.0,
    isolated_ids: set[int] | None = None,
) -> str:
    """Формирует черный ебанутый пост для тредов /b/ и /thread/ с анонимными хешами."""
    from common.anon_identity import get_anon_id
    iso_set = {int(u) for u in (isolated_ids or set())}
    tmpl = random.choice(AIRDROP_BOARD_TEMPLATES)
    lines = [
        tmpl["title"] + "\n",
        tmpl["intro"].format(total_posts_week=total_posts_week) + "\n",
        f"🏦 <b>Общий фонд распила:</b> <code>{int(total_pool):,} ₪</code>",
    ]
    if surplus_bonus > 0:
        lines.append(f"💰 <b>Бонус-дивиденд казны:</b> <code>+{int(surplus_bonus):,} ₪</code>")
    lines.append(f"👥 <b>Награждено стахановцев:</b> <code>{total_recipients}</code>")
    if remaining_fund > 0:
        lines.append(f"🛥️ <b>Казна Яхты Абу:</b> оплачено из казны, остаток: <code>{int(remaining_fund):,} ₪</code>\n")
    else:
        lines.append("")

    lines.append("🏆 <b>ТОП-10 ГЛАВНЫХ ЗАДРОТОВ БОРДЫ:</b>")
    for rank, item in enumerate(top_allocations[:10], 1):
        title = RANK_TITLES.get(rank, f"🎖 <i>Анон #{rank}</i>")
        is_iso = bool(item.get("is_isolated")) or int(item["user_id"]) in iso_set
        anon_hash = "Анон" if is_iso else get_anon_id(item["user_id"], stream="ru")
        lines.append(
            f"{rank}. {title} [<code>{anon_hash}</code>]: "
            f"+<b>{item['payout']:,} ₪</b> <i>({item['posts_count']} шт.)</i>"
        )

    lines.append("\n" + tmpl["footer"])
    return "\n".join(lines)


def format_airdrop_pm_notification(payout: int, posts_count: int, rank: int, total_recipients: int, user_id: int = 0) -> str:
    """Формирует персональное уведомление с черным юмором для пользователя в ЛС."""
    from common.anon_identity import get_anon_id
    tmpl = random.choice(AIRDROP_PM_TEMPLATES)
    anon_hash = get_anon_id(user_id, stream="ru") if user_id else "Анон"
    return tmpl.format(
        payout=payout,
        posts_count=posts_count,
        rank=rank,
        total_recipients=total_recipients,
        anon_hash=anon_hash
    )


async def execute_weekly_airdrop(db, bots: dict[str, Bot]) -> dict:
    """
    Выполняет полный цикл начисления еженедельного аирдропа:
    - Защита от двойного запуска через GlobalStats (5 дней).
    - Транзакционное списание шекелей из Казны Яхты Абу (закрытый контур).
    - Транзакционное начисление шекелей и запись в UserTransactions.
    - Анонс в треды и ЛС получателям.
    """
    from common.database import (
        add_user_global_balance, record_user_transaction, create_post,
        deduct_from_abu_fund, get_abu_fund_total
    )
    from common.db_pool import db_lock

    now_ts = time.time()

    # 1. Проверяем, не выполнялась ли раздача в последние 5 дней (защита от дублей)
    last_run_ts = 0.0
    async with db_lock:
        async with db.execute("SELECT value FROM GlobalStats WHERE key = 'last_weekly_airdrop_run'") as cur:
            row = await cur.fetchone()
            if row and row[0]:
                try:
                    last_run_ts = float(row[0])
                except ValueError:
                    last_run_ts = 0.0

    if last_run_ts > 0 and (now_ts - last_run_ts) < (5 * 86400):
        logger.info(f"Weekly airdrop skipped: already executed recently at {last_run_ts}")
        return {"status": "skipped", "reason": "already_ran_recently"}

    # 2. Собираем авторов за 7 дней
    contributors = await fetch_weekly_contributors(db, days=7, min_posts=MIN_POSTS_REQUIRED)
    if not contributors:
        logger.warning("Weekly airdrop: no qualifying contributors found.")
        return {"status": "skipped", "reason": "no_contributors"}

    total_posts_week = sum(c["posts_count"] for c in contributors)
    # Проверяем баланс Казны Яхты Абу (закрытый контур экономики)
    current_fund = await get_abu_fund_total(db)
    if current_fund <= 0:
        logger.warning("Weekly airdrop skipped: Abu Yacht Fund is empty (0 ₪).")
        return {"status": "skipped", "reason": "abu_fund_empty"}

    base_pool = calculate_weekly_pool(total_posts_week, abu_fund_total=current_fund)
    surplus_bonus = calculate_weekly_surplus_dividend(current_fund)
    total_pool = round(base_pool + surplus_bonus, 2)
    if total_pool > current_fund:
        total_pool = round(current_fund * 0.5, 2)
        surplus_bonus = max(0.0, round(total_pool - base_pool, 2))

    if total_pool < len(contributors):
        logger.warning(f"Weekly airdrop skipped: pool ({total_pool:.0f} ₪) too low for {len(contributors)} contributors.")
        return {"status": "skipped", "reason": "abu_fund_empty"}

    allocations = compute_airdrop_allocations(contributors, total_pool)

    # 3. Транзакционно начисляем баланс внутри атомарной db_transaction
    from common.db_pool import db_transaction

    total_credited = 0
    credited_count = 0
    remaining_fund = current_fund

    async with db_lock:
        async with db_transaction(db):
            for item in allocations:
                uid = item["user_id"]
                payout = item["payout"]
                if payout <= 0:
                    continue
                try:
                    await add_user_global_balance(db, uid, "b", float(payout))
                    tx_desc = (
                        f"Еженедельный аирдроп за {item['posts_count']} постов (вкл. бонус-дивиденд казны)"
                        if surplus_bonus > 0
                        else f"Еженедельный аирдроп за {item['posts_count']} постов"
                    )
                    await record_user_transaction(
                        db=db,
                        user_id=uid,
                        amount=float(payout),
                        category="airdrop",
                        description=tx_desc
                    )
                    credited_count += 1
                    total_credited += payout
                except Exception as e:
                    logger.error(f"Failed to credit airdrop for user {uid}: {e}")

            # Фиксируем дату успешного выполнения
            await db.execute(
                """
                INSERT INTO GlobalStats (key, value) VALUES ('last_weekly_airdrop_run', ?)
                ON CONFLICT(key) DO UPDATE SET value = ?
                """,
                (str(now_ts), str(now_ts))
            )

            # Списываем средства из Казны Яхты Абу ровно столько, сколько реально начислено
            if total_credited > 0:
                remaining_fund = await deduct_from_abu_fund(db, float(total_credited), reason="weekly_airdrop")
            else:
                remaining_fund = await get_abu_fund_total(db)

    logger.info(
        f"🛥️ [AIRDROP] Из Казны Яхты Абу списано {total_credited:,} ₪ "
        f"(бонус-дивиденд: {int(surplus_bonus):,} ₪). Остаток в казне: {remaining_fund:,.2f} ₪"
    )
    logger.info(f"✅ [AIRDROP] Успешно начислено {total_credited:,} ₪ ({credited_count} получателей).")

    if total_credited <= 0 or credited_count == 0:
        logger.warning("[AIRDROP] No recipients actually credited (total_credited=0). Skipping announcement.")
        return {
            "status": "skipped",
            "reason": "no_payout_credited",
            "total_pool": 0,
            "recipients_count": 0,
            "total_posts": total_posts_week,
            "surplus_bonus": 0,
        }

    # 4. Публикация общего анонса в треды /b/ и /thread/ (ЧТО ДОЙДЕТ ВСЕМ АНОНАМ)
    isolated_ids = {int(item["user_id"]) for item in allocations if item.get("is_isolated")}
    announcement_text = format_airdrop_board_announcement(
        total_pool=total_credited,
        total_recipients=credited_count,
        total_posts_week=total_posts_week,
        top_allocations=allocations,
        remaining_fund=remaining_fund,
        surplus_bonus=surplus_bonus,
        isolated_ids=isolated_ids,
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
        "archive_allowed": True
    }
    airdrop_kb = None
    try:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        airdrop_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="💳 Кошелёк", callback_data="prof_wallet"),
                InlineKeyboardButton(text="🛒 Магазин", callback_data="prof_shop"),
                InlineKeyboardButton(text="💰 Гайд", callback_data="help:economy"),
            ],
            [
                InlineKeyboardButton(text="📈 Тотализатор (/bet)", callback_data="bet:hub"),
                InlineKeyboardButton(text="⚖️ Суд (/court)", callback_data="court:info"),
            ],
        ])
    except Exception:
        airdrop_kb = None
    # Публикуем каноничный пост один раз, чтобы избежать дублирования post_num в Posts
    canonical_pnum = await create_post(
        author_id=0,
        board_id="b",
        content=content,
        timestamp=time.time(),
        stream="ru"
    )
    for target_board in ["b", "thread"]:
        try:
            pnum = canonical_pnum
            # Ставим в очередь доставки борды, чтобы сообщение ушло ВСЕМ активным анонам в Telegram:
            try:
                from shared_state import (
                    board_data, enqueue_board_message, storage_lock,
                    state, post_to_messages, messages_storage
                )
                b_users = board_data.get(target_board, {}).get("users", {})
                active_users = set(b_users.get("active", set())) - set(b_users.get("banned", set()))
                if pnum and active_users:
                    async with storage_lock:
                        state['post_counter'] = max(state.get('post_counter', 0), pnum)
                        post_to_messages.setdefault(pnum, {})
                        if pnum not in messages_storage:
                            messages_storage[pnum] = {
                                'board_id': 'b',
                                'author_id': 0,
                                'content': content,
                                'timestamp': time.time()
                            }
                    enqueue_payload = {
                        "recipients": active_users,
                        "board_id": target_board,
                        "post_num": pnum,
                        "author_id": 0,
                        "author_name": "Абу",
                        "content": content,
                        "reply_to": None,
                        "is_op": False
                    }
                    if airdrop_kb is not None:
                        enqueue_payload["keyboard"] = airdrop_kb
                    await enqueue_board_message(target_board, enqueue_payload)
                if pnum:
                    try:
                        from archive_manager import _forward_post_to_realtime_archive
                        from common.task_manager import spawn_task
                        from shared_state import GLOBAL_BOTS
                        target_bot = (bots.get(target_board) if bots else None) or (GLOBAL_BOTS.get(target_board) if GLOBAL_BOTS else None) or (bots.get("b") if bots else None)
                        if target_bot:
                            spawn_task(_forward_post_to_realtime_archive(
                                bot_instance=target_bot,
                                board_id=target_board,
                                post_num=pnum,
                                content=content,
                                is_shadow_muted=False
                            ))
                    except Exception as arc_err:
                        logger.warning(f"Failed to forward airdrop post #{pnum} to archive: {arc_err}")
            except Exception as broadcast_err:
                logger.warning(f"Failed to enqueue airdrop broadcast for {target_board}: {broadcast_err}")
        except Exception as post_err:
            logger.error(f"Failed to post airdrop announcement to {target_board}: {post_err}")

    # 5. Рассылка персональных уведомлений (ЧТО ДОЙДЕТ ИНДИВИДУАЛЬНО КАЖДОМУ)
    active_bots_list = list(bots.values()) if bots else []
    total_recipients = len(allocations)

    async def _send_pm_notifications():
        from common.database import create_alert
        for rank, item in enumerate(allocations, 1):
            uid = item["user_id"]
            payout = item["payout"]
            posts_cnt = item["posts_count"]
            pm_text = format_airdrop_pm_notification(
                payout=payout,
                posts_count=posts_cnt,
                rank=rank,
                total_recipients=total_recipients,
                user_id=uid
            )

            # 1. Личное сообщение в Telegram (пробуем ботов по очереди)
            for b in active_bots_list:
                try:
                    await b.send_message(chat_id=uid, text=pm_text, parse_mode="HTML")
                    break
                except Exception:
                    continue

            # 2. Персистентный внутриигровой алерт в БД (UserAlerts)
            # Если ЛС закрыт или бот заблокирован — уведомление всплывет в боте при первой активности!
            try:
                alert_text = (
                    f"💰 <b>ЕЖЕНЕДЕЛЬНЫЙ АИРДРОП:</b> Тебе начислено <b>+{payout:,} ₪</b> "
                    f"за {posts_cnt} постов на этой неделе (Ранг #{rank})! Проверь /wallet"
                )
                await create_alert(
                    user_id=uid,
                    content=alert_text,
                    target_board='all'
                )
            except Exception as alert_err:
                logger.warning(f"Failed to create persistent alert for user {uid}: {alert_err}")

            await asyncio.sleep(0.05)

    if active_bots_list:
        from common.task_manager import spawn_task
        spawn_task(_send_pm_notifications())

    return {
        "status": "success",
        "total_pool": total_credited,
        "recipients_count": credited_count,
        "total_posts": total_posts_week,
        "surplus_bonus": int(surplus_bonus),
    }


async def weekly_airdrop_loop(bots: dict[str, Bot]):
    """
    Фоновый воркер еженедельного аирдропа:
    - При первом старте: стартует СЕГОДНЯ ровно через 15 минут (900 сек).
    - В дальнейшем: регулярная рассылка строго раз в неделю (каждые 7 дней от последней).
    - При перезапусках бота: проверяет время последней раздачи и точно рассчитывает остаток сна до следующей недели.
    """
    from common.db_pool import get_pool, db_lock

    await asyncio.sleep(20)  # Даем 20 секунд на прогрев соединений при старте

    while True:
        try:
            db = await get_pool()
            now_ts = time.time()
            last_run_ts = 0.0

            async with db_lock:
                async with db.execute("SELECT value FROM GlobalStats WHERE key = 'last_weekly_airdrop_run'") as cur:
                    row = await cur.fetchone()
                    if row and row[0]:
                        try:
                            last_run_ts = float(row[0])
                        except ValueError:
                            last_run_ts = 0.0

            target_dt, sleep_seconds = get_seconds_until_next_weekly_run(last_run_ts, now_ts)

            if last_run_ts <= 0:
                print(
                    f"🎁 [AIRDROP] СЕГОДНЯ ПЕРВЫЙ ЗАПУСК! Раздача начнется ровно через 15 минут "
                    f"({target_dt.strftime('%Y-%m-%d %H:%M:%S')} MSK)..."
                )
                await asyncio.sleep(sleep_seconds)
            elif sleep_seconds > 0:
                print(
                    f"🎁 [AIRDROP] Следующая еженедельная выплата активным анонам запланирована на "
                    f"{target_dt.strftime('%Y-%m-%d %H:%M:%S')} MSK (через {sleep_seconds / 3600:.1f} ч)"
                )
                await asyncio.sleep(sleep_seconds)

            # Настало время раздачи!
            print("🎁 [AIRDROP] Время еженедельной раздачи шекелей! Запуск процедуры...")
            result = await execute_weekly_airdrop(db, bots)
            print(f"🎁 [AIRDROP] Результат раздачи: {result}")

            # Пауза после раздачи, чтобы гарантированно сместить now_ts вперед
            await asyncio.sleep(300)

        except Exception as e:
            logger.error(f"Error in weekly_airdrop_loop: {e}")
            await asyncio.sleep(60)
