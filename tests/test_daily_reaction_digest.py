# -*- coding: utf-8 -*-
"""
tests/test_daily_reaction_digest.py — Comprehensive Test Suite for Daily Reaction Digest & Rewards.

Verifies:
1. Reaction collection & nomination determination:
   - Based OP of the day (positive reactions leader -> +25,000 shekels + title/badge)
   - Clown / Shit of the day (negative reactions leader -> public shaming + 1 shekel + badge)
   - Sacred Pasta of the day (thinking/shock reactions leader post -> +5,000 shekels + badge)
   - Self-reaction exclusion (anti-self-boost)
   - Virtual mimicry anon exclusions from winner spots
2. Financial atomicity & ledger invariants:
   - Users.balance atomic updates inside db_transaction
   - Exact records in UserTransactions with category 'daily_digest_reward'
   - Idempotency: duplicate runs for the same date cannot double-pay rewards
3. Inventory & passport integration:
   - Active_items daily_titles and badges persistence
   - format_user_daily_title display formatting
4. Digest card formatting & Telegram broadcast:
   - Authentic 2ch board formatting
   - Strict anonymity (no raw user_ids)
   - HTML-escaping of pasta snippets
   - Bot send_message execution and error handling
"""

import asyncio
from datetime import datetime, timezone, timedelta
import json
import time
from unittest import mock
import pytest

from daily_digest import (
    BASED_OP_REWARD,
    CLOWN_REWARD,
    SACRED_PASTA_REWARD,
    BASED_OP_TITLE,
    CLOWN_TITLE,
    SACRED_PASTA_TITLE,
    BASED_OP_BADGE_ID,
    CLOWN_BADGE_ID,
    SACRED_PASTA_BADGE_ID,
    DailyReactionStats,
    collect_daily_reaction_stats,
    award_daily_digest_winners,
    format_daily_digest_card,
    publish_daily_digest,
    run_daily_reaction_digest,
    format_user_daily_title,
    update_user_daily_badges,
)

UTC = timezone.utc


@pytest.mark.asyncio
async def test_collect_daily_reaction_stats_empty(isolated_test_db):
    """Проверка сбора статистики при полном отсутствии постов за период."""
    db = isolated_test_db
    now_ts = 1764300000.0  # Фиксированная точка во времени

    stats = await collect_daily_reaction_stats(
        db,
        start_ts=now_ts - 86400,
        end_ts=now_ts,
        digest_date="2026-11-28"
    )

    assert stats.digest_date == "2026-11-28"
    assert stats.total_posts == 0
    assert stats.total_reactions == 0
    assert stats.positive_reactions_total == 0
    assert stats.negative_reactions_total == 0
    assert stats.thinking_reactions_total == 0
    assert stats.based_op_id is None
    assert stats.clown_id is None
    assert stats.sacred_pasta_post_num is None


@pytest.mark.asyncio
async def test_collect_daily_reaction_stats_nominations_and_filters(isolated_test_db):
    """
    Проверка выявления номинантов, корректной фильтрации реакций на самого себя
    и исключения служебных ботов из числа призеров.
    """
    db = isolated_test_db
    start_ts = 1764200000.0
    end_ts = start_ts + 86400
    mid_ts = start_ts + 3600

    # 1. Автор 101: 4 положительных реакции от анонов 201, 202, 203 + 1 self-reaction (должна быть отсеяна)
    post_101_content = {
        "text": "Годный гайд по выживанию на дваче",
        "reactions": {
            "users": {
                "201": ["👍", "🔥"],
                "202": ["❤️"],
                "203": ["😂"],
                "101": ["🔥", "👍"]  # self-reaction: must be skipped for author score
            }
        }
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 101, ?, 'Годный гайд по выживанию на дваче', ?)",
        (json.dumps(post_101_content), mid_ts)
    )

    # 2. Автор 102: 5 негативных реакций (💩, 🤡, 🤮) -> претендент на Клоуна
    post_102_content = {
        "text": "Я считаю что анимешники должны страдать",
        "reactions": {
            "users": {
                "201": ["💩", "🤡"],
                "202": ["🤮"],
                "203": ["👎", "💩"]
            }
        }
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 102, ?, 'Я считаю что анимешники должны страдать', ?)",
        (json.dumps(post_102_content), mid_ts + 10)
    )

    # 3. Автор 103: пост с 4 реакциями размышлений и шока (🤔, 🤯, 🧐, 😱) -> Священная Паста
    post_103_content = {
        "text": "Если вселенная бесконечна, то где-то существует борда без шизофреников...",
        "reactions": {
            "users": {
                "201": ["🤔", "🤯"],
                "202": ["🧐"],
                "203": ["😱"]
            }
        }
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 103, ?, 'Если вселенная бесконечна, то где-то существует борда без шизофреников...', ?)",
        (json.dumps(post_103_content), mid_ts + 20)
    )

    # 4. Виртуальный бот 770100005: 10 положительных реакций, но бот НЕ может быть номинантом
    bot_content = {
        "text": "Виртуальный шитпост",
        "reactions": {
            "users": {
                "201": ["🔥", "🔥", "🔥", "🔥", "🔥"]
            }
        }
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 770100005, ?, 'Виртуальный шитпост', ?)",
        (json.dumps(bot_content), mid_ts + 30)
    )

    stats = await collect_daily_reaction_stats(db, start_ts=start_ts, end_ts=end_ts, digest_date="2026-11-27")

    assert stats.total_posts == 4
    # Базированный ОП: Автор 101 (дедуплицировано по (user_id, bucket, post_num))
    assert stats.based_op_id == 101
    assert stats.based_op_reactions == 3

    # Главный Клоун: Автор 102 (дедуплицировано по (user_id, bucket, post_num))
    assert stats.clown_id == 102
    assert stats.clown_reactions == 3

    # Священная Паста: Автор 103 (дедуплицировано по (user_id, bucket, post_num))
    assert stats.sacred_pasta_author_id == 103
    assert stats.sacred_pasta_reactions == 3
    assert "Если вселенная бесконечна" in stats.sacred_pasta_snippet


@pytest.mark.asyncio
async def test_award_daily_digest_winners_and_idempotency(isolated_test_db):
    """
    Проверка атомарного начисления шекелей, записи в UserTransactions,
    сохранения бейджей/титулов в active_items и защиты от повторных начислений.
    """
    db = isolated_test_db
    digest_date = "2026-11-28"

    # Предустанавливаем пользователей с начальным балансом
    await db.execute("INSERT INTO Users (user_id, board_id, balance, status) VALUES (501, 'b', 1000.0, 'active')")
    await db.execute("INSERT INTO Users (user_id, board_id, balance, status) VALUES (502, 'b', 50.0, 'active')")
    await db.execute("INSERT INTO Users (user_id, board_id, balance, status) VALUES (503, 'b', 500.0, 'active')")

    stats = DailyReactionStats(
        digest_date=digest_date,
        start_ts=1764200000.0,
        end_ts=1764286400.0,
        total_posts=10,
        total_reactions=25,
        based_op_id=501,
        based_op_reactions=12,
        clown_id=502,
        clown_reactions=8,
        sacred_pasta_post_num=999,
        sacred_pasta_author_id=503,
        sacred_pasta_reactions=6,
        sacred_pasta_snippet="Шедевральная паста"
    )

    # 1-й запуск: награждение должно пройти успешно
    award_res = await award_daily_digest_winners(db, stats)
    assert award_res["status"] == "awarded"
    assert award_res["based_op"]["reward"] == BASED_OP_REWARD
    assert award_res["clown"]["reward"] == CLOWN_REWARD
    assert award_res["sacred_pasta"]["reward"] == SACRED_PASTA_REWARD

    # Проверка балансов
    async with db.execute("SELECT balance, active_items FROM Users WHERE user_id = 501") as c:
        row501 = await c.fetchone()
        assert row501[0] == 1000.0 + BASED_OP_REWARD
        items501 = json.loads(row501[1])
        assert items501["daily_titles"]["title"] == BASED_OP_TITLE
        assert items501["badges"][BASED_OP_BADGE_ID]["count"] == 1

    async with db.execute("SELECT balance, active_items FROM Users WHERE user_id = 502") as c:
        row502 = await c.fetchone()
        assert row502[0] == 50.0 + CLOWN_REWARD
        items502 = json.loads(row502[1])
        assert items502["daily_titles"]["title"] == CLOWN_TITLE
        assert items502["badges"][CLOWN_BADGE_ID]["count"] == 1

    async with db.execute("SELECT balance, active_items FROM Users WHERE user_id = 503") as c:
        row503 = await c.fetchone()
        assert row503[0] == 500.0 + SACRED_PASTA_REWARD
        items503 = json.loads(row503[1])
        assert items503["daily_titles"]["title"] == SACRED_PASTA_TITLE
        assert items503["badges"][SACRED_PASTA_BADGE_ID]["count"] == 1

    # Проверка записей в UserTransactions
    async with db.execute(
        "SELECT user_id, amount, category, description FROM UserTransactions WHERE category = 'daily_digest_reward'"
    ) as c:
        tx_rows = await c.fetchall()
        assert len(tx_rows) == 3
        tx_dict = {r[0]: (r[1], r[2], r[3]) for r in tx_rows}
        assert tx_dict[501][0] == BASED_OP_REWARD
        assert tx_dict[502][0] == CLOWN_REWARD
        assert tx_dict[503][0] == SACRED_PASTA_REWARD

    # Проверка записи в DailyDigestHistory
    async with db.execute("SELECT digest_date, based_op_id, clown_id, sacred_pasta_post_num FROM DailyDigestHistory WHERE digest_date = ?", (digest_date,)) as c:
        hist_row = await c.fetchone()
        assert hist_row is not None
        assert hist_row[0] == digest_date
        assert hist_row[1] == 501
        assert hist_row[2] == 502
        assert hist_row[3] == 999

    # 2-й запуск БЕЗ флага force (проверка идемпотентности): не должно начислить повторно!
    second_res = await award_daily_digest_winners(db, stats, force=False)
    assert second_res["status"] == "already_awarded"

    # Балансы не должны измениться
    async with db.execute("SELECT balance FROM Users WHERE user_id = 501") as c:
        row501_repeat = await c.fetchone()
        assert row501_repeat[0] == 1000.0 + BASED_OP_REWARD

    # Количество транзакций должно остаться ровно 3
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE category = 'daily_digest_reward'") as c:
        cnt_row = await c.fetchone()
        assert cnt_row[0] == 3


def test_format_daily_digest_card_and_anonymity():
    """
    Проверка генерации карточки:
    - Соблюдение анонимности (сырые user_id не утекают)
    - Экранирование HTML-сниппетов
    - Наличие всех блоков
    """
    stats = DailyReactionStats(
        digest_date="2026-11-28",
        start_ts=1764200000.0,
        end_ts=1764286400.0,
        total_posts=142,
        total_reactions=589,
        positive_reactions_total=320,
        negative_reactions_total=180,
        thinking_reactions_total=89,
        based_op_id=123456789,
        based_op_reactions=45,
        clown_id=987654321,
        clown_reactions=38,
        sacred_pasta_post_num=45678,
        sacred_pasta_author_id=11223344,
        sacred_pasta_reactions=19,
        sacred_pasta_snippet="<b>Опасный тег</b> <script>alert(1)</script> и философская мысль"
    )

    card = format_daily_digest_card(stats, stream='ru')

    # Проверка заголовка и даты
    assert "СУТОЧНЫЙ ДАЙДЖЕСТ РЕАКЦИЙ ТГАЧ | 2026-11-28" in card
    assert "Постов: <code>142</code>" in card or "Опубликовано постов: <code>142</code>" in card
    assert "Всего реакций: <code>589</code>" in card

    # Строго проверяем, что сырые Telegram user_id НЕ фигурируют в публичной карточке
    assert "123456789" not in card
    assert "987654321" not in card
    assert "11223344" not in card

    # Проверяем наличие наград и названий
    assert "25,000 ₪" in card
    assert "1 ржавый шекель" in card or "1 ₪" in card
    assert "5,000 ₪" in card
    assert "#45678" in card

    # Проверяем экранирование опасного HTML
    assert "<script>" not in card
    assert "&lt;script&gt;" in card


def test_format_user_daily_title():
    """Проверка форматирования титулов для команды /passport."""
    # Пустой словарь
    assert format_user_daily_title({}) == ""
    assert format_user_daily_title(None) == ""

    # Базированный ОП
    items_op = {
        "daily_titles": {
            "title": BASED_OP_TITLE,
            "nomination": "based_op",
            "date": "2026-11-28"
        }
    }
    op_str = format_user_daily_title(items_op)
    assert "👑 <b>Титул суток:</b>" in op_str
    assert BASED_OP_TITLE in op_str
    assert "2026-11-28" in op_str

    # Главный Клоун
    items_clown = {
        "daily_titles": {
            "title": CLOWN_TITLE,
            "nomination": "clown",
            "date": "2026-11-28"
        }
    }
    clown_str = format_user_daily_title(items_clown)
    assert "🤡 <b>Клеймо суток:</b>" in clown_str
    assert CLOWN_TITLE in clown_str

    # Священная Паста
    items_pasta = {
        "daily_titles": {
            "title": SACRED_PASTA_TITLE,
            "nomination": "sacred_pasta",
            "date": "2026-11-28"
        }
    }
    pasta_str = format_user_daily_title(items_pasta)
    assert "📜 <b>Шедевр суток:</b>" in pasta_str
    assert SACRED_PASTA_TITLE in pasta_str


@pytest.mark.asyncio
async def test_publish_daily_digest_bot_dispatch():
    """Проверка отправки карточки ботом в канал."""
    stats = DailyReactionStats(
        digest_date="2026-11-28",
        start_ts=1764200000.0,
        end_ts=1764286400.0,
        total_posts=10,
        total_reactions=50
    )

    mock_bot = mock.AsyncMock()

    # 1. Успешная отправка
    ok = await publish_daily_digest(mock_bot, stats, target_chat_id=-1001234567890)
    assert ok is True
    mock_bot.send_message.assert_awaited_once()
    call_args = mock_bot.send_message.call_args[1]
    assert call_args["chat_id"] == -1001234567890
    assert call_args["parse_mode"] == "HTML"
    assert "СУТОЧНЫЙ ДАЙДЖЕСТ" in call_args["text"]

    # 2. Ошибка API
    mock_bot.reset_mock()
    mock_bot.send_message.side_effect = Exception("Telegram Server Error")
    failed = await publish_daily_digest(mock_bot, stats, target_chat_id=-1001234567890)
    assert failed is False

    # 3. Отсутствие бота
    none_bot_res = await publish_daily_digest(None, stats, target_chat_id=-1001234567890)
    assert none_bot_res is False


@pytest.mark.asyncio
async def test_run_daily_reaction_digest_end_to_end(isolated_test_db):
    """
    Сквозной интеграционный тест вызова run_daily_reaction_digest:
    - посты в базе
    - запуск за целевую дату
    - начисление и генерация отчета
    """
    db = isolated_test_db
    target_date = "2026-11-25"
    start_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC)
    mid_ts = start_dt.timestamp() + 7200

    # Создаем посты в целевую дату
    post_author_777 = {
        "text": "Лучший пост двадцатипятилетия",
        "reactions": {"users": {"888": ["🔥", "👍", "❤️", "💯"]}}
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 777, ?, 'Лучший пост двадцатипятилетия', ?)",
        (json.dumps(post_author_777), mid_ts)
    )

    mock_bot = mock.AsyncMock()
    bots = {"b": mock_bot}

    res = await run_daily_reaction_digest(
        db=db,
        bots=bots,
        force=False,
        target_date_str=target_date
    )

    assert res["status"] == "awarded"
    assert res["digest_date"] == target_date
    assert res["based_op"]["user_id"] == 777
    assert res["based_op"]["reward"] == BASED_OP_REWARD
    assert res["published"] is True

    # Проверяем, что бот получил вызов отправки
    mock_bot.send_message.assert_awaited_once()

    # Проверяем начисление в базе
    async with db.execute("SELECT balance FROM Users WHERE user_id = 777") as c:
        row = await c.fetchone()
        assert row is not None
        assert row[0] == BASED_OP_REWARD


@pytest.mark.asyncio
async def test_edge_case_zero_reactions_with_posts(isolated_test_db):
    """
    Граничный случай 1: За сутки опубликовано множество постов, но реакций ровно 0.
    Система не должна падать, не начисляет никаких шекелей и формирует валидную карточку.
    """
    db = isolated_test_db
    target_date = "2026-11-20"
    start_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC)
    base_ts = start_dt.timestamp() + 1000

    # Создаем 5 постов с пустыми реакциями
    for i in range(5):
        post_content = {"text": f"Тихий пост номер {i}", "reactions": {"users": {}}}
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
            "VALUES ('b', ?, ?, ?, ?)",
            (3000 + i, json.dumps(post_content), f"Тихий пост номер {i}", base_ts + i * 100)
        )

    stats = await collect_daily_reaction_stats(
        db,
        start_ts=start_dt.timestamp(),
        end_ts=start_dt.timestamp() + 86400,
        digest_date=target_date
    )

    assert stats.total_posts == 5
    assert stats.total_reactions == 0
    assert stats.based_op_id is None
    assert stats.clown_id is None
    assert stats.sacred_pasta_post_num is None

    # Награждение
    award_res = await award_daily_digest_winners(db, stats)
    assert award_res["status"] == "awarded"
    assert award_res["based_op"] is None
    assert award_res["clown"] is None
    assert award_res["sacred_pasta"] is None

    # В леджере транзакций должно быть 0 записей
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE category = 'daily_digest_reward'") as c:
        cnt_row = await c.fetchone()
        assert cnt_row[0] == 0

    # Карточка генерируется корректно с плейсхолдерами
    card = format_daily_digest_card(stats)
    assert "Опубликовано постов: <code>5</code>" in card
    assert "Всего реакций: <code>0</code>" in card
    assert "Сегодня никто не заслужил уважения борды" in card
    assert "Удивительно, но сегодня обошлось без эпических сливов" in card
    assert "Философов и шок-контента сегодня не нашлось" in card


@pytest.mark.asyncio
async def test_edge_case_tie_breaking_deterministic(isolated_test_db):
    """
    Граничный случай 2: Ничья (Tie) между авторами.
    Проверяет, что при равном количестве голосов побеждает автор с более ранним постом (детерминизм).
    """
    db = isolated_test_db
    target_date = "2026-11-21"
    start_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC)
    t0 = start_dt.timestamp()

    # --- Tie за Базированного ОП ---
    # Автор 401: пост в t0 + 100, набрал 3 лайка
    p401 = {"text": "Ранний базис", "reactions": {"users": {"901": ["🔥", "👍", "❤️"]}}}
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 401, ?, 'Ранний базис', ?)",
        (json.dumps(p401), t0 + 100)
    )
    # Автор 402: пост в t0 + 200, набрал ТОЖЕ 3 лайка
    p402 = {"text": "Поздний базис", "reactions": {"users": {"902": ["🔥", "👍", "❤️"]}}}
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 402, ?, 'Поздний базис', ?)",
        (json.dumps(p402), t0 + 200)
    )

    # --- Tie за Главного Клоуна ---
    # Автор 501: пост в t0 + 150, набрал 2 сажи
    p501 = {"text": "Ранний кринж", "reactions": {"users": {"901": ["💩", "🤡"]}}}
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 501, ?, 'Ранний кринж', ?)",
        (json.dumps(p501), t0 + 150)
    )
    # Автор 502: пост в t0 + 250, набрал ТОЖЕ 2 сажи
    p502 = {"text": "Поздний кринж", "reactions": {"users": {"902": ["💩", "🤡"]}}}
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 502, ?, 'Поздний кринж', ?)",
        (json.dumps(p502), t0 + 250)
    )

    # --- Tie за Священную Пасту (минимум 2 уникальных реактора) ---
    # Пост 1 (t0 + 300): 2 уникальных реактора размышлений
    p_pasta1 = {"text": "Ранняя мысль", "reactions": {"users": {"901": ["🤔", "🤯"], "903": ["🧐"]}}}
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) VALUES (7001, 'b', 601, ?, 'Ранняя мысль', ?)",
        (json.dumps(p_pasta1), t0 + 300)
    )
    # Пост 2 (t0 + 400): ТОЖЕ 2 уникальных реактора размышлений
    p_pasta2 = {"text": "Поздняя мысль", "reactions": {"users": {"902": ["🤔", "🤯"], "904": ["😱"]}}}
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) VALUES (7002, 'b', 602, ?, 'Поздняя мысль', ?)",
        (json.dumps(p_pasta2), t0 + 400)
    )

    stats = await collect_daily_reaction_stats(
        db,
        start_ts=t0,
        end_ts=t0 + 86400,
        digest_date=target_date
    )

    # Детерминированный tie-break (с дедупликацией 1 голос на юзера/категорию/пост):
    # 401 опубликован раньше 402 -> побеждает 401
    assert stats.based_op_id == 401
    assert stats.based_op_reactions == 1

    # 501 опубликован раньше 502 -> клоуном становится 501
    assert stats.clown_id == 501
    assert stats.clown_reactions == 1

    # Пост 7001 опубликован раньше 7002 -> пастой становится 7001
    assert stats.sacred_pasta_post_num == 7001
    assert stats.sacred_pasta_author_id == 601
    assert stats.sacred_pasta_reactions == 2


def test_edge_case_dangerous_html_and_special_chars():
    """
    Граничный случай 3: Текст поста ОП и пасты содержит вредоносный HTML,
    XSS-векторы, незакрытые теги, амперсанды, кавычки и иероглифы.
    Форматирование не падает и полностью экранирует вывод.
    """
    malicious_text = (
        "<script>alert('XSS')</script> "
        "<img src=x onerror=stealCookies()> "
        "&& <b>bold unclosed <i>italic "
        "\"quotes\" & 'single' < > \x00 "
        "日本語と絵文字 🔥💩🤡"
    )

    stats = DailyReactionStats(
        digest_date="2026-11-22",
        start_ts=1764200000.0,
        end_ts=1764286400.0,
        total_posts=1,
        total_reactions=10,
        sacred_pasta_post_num=8888,
        sacred_pasta_author_id=9999,
        sacred_pasta_reactions=5,
        sacred_pasta_snippet=malicious_text
    )

    card = format_daily_digest_card(stats, stream='ru')

    # Проверяем экранирование всех опасных тегов и сущностей
    assert "<script>" not in card
    assert "&lt;script&gt;" in card
    assert "<img" not in card
    assert "&lt;img" in card
    assert "&amp;&amp;" in card
    assert "&quot;quotes&quot;" in card
    assert "#8888" in card
    assert "日本語と絵文字" in card


@pytest.mark.asyncio
async def test_edge_case_crash_during_publication_restart_idempotency(isolated_test_db):
    """
    Граничный случай 4: Аварийное падение бота во время отправки в Telegram канал.
    Проверяет двухфазную целостность:
    - Phase 1 (Финансовый settlement) зафиксирован в SQLite.
    - При перезапуске бота награды повторно НЕ выдаются (идемпотентность баланса).
    - Карточка успешно досылается в канал и выставляется флаг is_published = 1.
    - При 3-м запуске система сразу возвращает already_completed.
    """
    db = isolated_test_db
    target_date = "2026-11-23"
    start_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC)
    mid_ts = start_dt.timestamp() + 5000

    # Создаем пост с положительными реакциями для автора 8881
    post_data = {"text": "Легендарный пост", "reactions": {"users": {"9991": ["🔥", "👍"]}}}
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 8881, ?, 'Легендарный пост', ?)",
        (json.dumps(post_data), mid_ts)
    )

    # ── ШАГ 1: Запуск с падающим ботом (симуляция Network timeout / Crash) ──
    failing_bot = mock.AsyncMock()
    failing_bot.send_message.side_effect = Exception("Telegram ConnectionResetError: Network is down")
    bots_failing = {"b": failing_bot}

    res_crash = await run_daily_reaction_digest(
        db=db,
        bots=bots_failing,
        force=False,
        target_date_str=target_date,
        target_chat_id=-100999888
    )

    # При сбое публикации награды НЕ начисляются (чтобы не печатать 30k ₪/день в пустоту)!
    assert res_crash["status"] == "publish_failed"
    assert res_crash["published"] is False

    # Баланс пользователя остался 0 (выплата только после успешной публикации)
    async with db.execute("SELECT balance FROM Users WHERE user_id = 8881") as c:
        row1 = await c.fetchone()
        assert (row1[0] if row1 else 0) == 0

    # Записей в леджере 0
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE user_id = 8881") as c:
        tx_cnt1 = await c.fetchone()
        assert tx_cnt1[0] == 0

    # В истории записи нет (неопубликованный прогон не блокирует повторную попытку)
    from common.database import get_daily_digest_record
    rec_after_crash = await get_daily_digest_record(db, target_date)
    assert rec_after_crash is None

    # ── ШАГ 2: Рестарт бота после падения (сеть восстановлена) ──
    recovered_bot = mock.AsyncMock()
    bots_recovered = {"b": recovered_bot}

    res_recovered = await run_daily_reaction_digest(
        db=db,
        bots=bots_recovered,
        force=False,
        target_date_str=target_date,
        target_chat_id=-100999888
    )

    # Публикация прошла -> награда начислена ровно 1 раз!
    assert res_recovered["status"] == "awarded"
    assert res_recovered["published"] is True
    recovered_bot.send_message.assert_awaited_once()

    # Баланс остался СТРОГО 25 000 ₪ (не удвоился до 50 000 ₪!)
    async with db.execute("SELECT balance FROM Users WHERE user_id = 8881") as c:
        row2 = await c.fetchone()
        assert row2[0] == BASED_OP_REWARD

    # В леджере по-прежнему ровно 1 транзакция
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE user_id = 8881") as c:
        tx_cnt2 = await c.fetchone()
        assert tx_cnt2[0] == 1

    # В базе статус обновился на is_published == 1
    rec_completed = await get_daily_digest_record(db, target_date)
    assert rec_completed["is_published"] is True

    # ── ШАГ 3: Третий запуск, когда дайджест уже полностью готов и опубликован ──
    third_bot = mock.AsyncMock()
    bots_third = {"b": third_bot}

    res_third = await run_daily_reaction_digest(
        db=db,
        bots=bots_third,
        force=False,
        target_date_str=target_date,
        target_chat_id=-100999888
    )

    assert res_third["status"] == "already_completed"
    assert res_third["published"] is True
    # Бот даже не вызывал send_message повторно
    third_bot.send_message.assert_not_awaited()

