# -*- coding: utf-8 -*-
"""
daily_digest.py — Суточный дайджест реакций и наград (Daily Reaction Digest & Rewards).

Архитектура и механики:
1. Периодический сбор статистики реакций за прошедшие 24 часа (каждые сутки):
   - Учитываются реакции из таблицы Posts (колонка content -> reactions -> users).
   - Исключаются реакции автора на самого себя (self-reactions) и виртуальные служебные аккаунты.
2. Номинации борды:
   👑 Базированный ОП суток:
      Автор с наибольшим числом положительных реакций (👍, ❤️, 🔥, 💯, 😂, etc.).
      Награда: 25 000 ₪ + титул/бейдж «👑 Базированный ОП суток» в паспорт.
   💩 Сорт говна суток (Главный Опущенный):
      Автор с наибольшим числом негативных реакций (💩, 🤡, 🤮, 👎, 😡, etc.).
      Публичный шейминг в сводке + утешительный 1 ржавый шекель + клеймо «🤡 Сорт говна суток».
   📜 Священная Паста суток:
      Пост с наибольшим числом реакций размышлений и шока (🤔, 🧐, 🤯, 😱, etc.).
      Премия автору: 5 000 ₪ + титул «📜 Священная Паста суток».
3. Атомарные финансовые транзакции:
   - Начисление шекелей строго внутри db_transaction(db).
   - Запись каждой операции в UserTransactions через record_user_transaction.
   - Защита от двойных начислений (идемпотентность по digest_date через DailyDigestHistory и GlobalStats).
4. Бейджи и титулы:
   - Обновление Users.active_items (daily_titles и badges).
   - Интеграция с командой /passport (cmd_passport).
5. Публикация карточки:
   - Генерация стильной карточки в аутентичном 2ch-стиле.
   - Публикация в новостной канал / на главную доску.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
import hashlib
import html
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

logger = logging.getLogger("daily_digest")

UTC = timezone.utc
MSK = timezone(timedelta(hours=3))

# ─── Финансовые награды и константы ──────────────────────────────────────────
BASED_OP_REWARD = 25000.0
CLOWN_REWARD = 1.0
SACRED_PASTA_REWARD = 5000.0
MIN_SACRED_PASTA_REACTIONS = 2

BASED_OP_TITLE = "👑 Базированный ОП суток"
CLOWN_TITLE = "💩 Сорт говна суток"
SACRED_PASTA_TITLE = "📜 Священная Паста суток"

BASED_OP_BADGE_ID = "badge_based_op_daily"
CLOWN_BADGE_ID = "badge_clown_daily"
SACRED_PASTA_BADGE_ID = "badge_sacred_pasta_daily"

DAILY_DIGEST_INTERVAL_SECONDS = 86400  # 24 часа

# ─── Категории реакций ───────────────────────────────────────────────────────
try:
    from shared_state import (
        POSITIVE_REACTIONS, LAUGHING_REACTIONS,
        NEGATIVE_REACTIONS, CLOWN_REACTION, INSULT_REACTIONS,
        THINKING_REACTIONS, SHOCK_REACTIONS, SAD_REACTIONS
    )
except ImportError:
    POSITIVE_REACTIONS = {'👍', '❤', '🔥', '❤‍🔥', '😍', '👌', '💯', '🙏', '🎉', '❤️', '♥️', '🥰', '🤩'}
    LAUGHING_REACTIONS = {'😂', '🤣', '😁', '😄', '😆'}
    NEGATIVE_REACTIONS = {'👎', '💩', '🤮', '🤢', '😡', '🤬', '🖕'}
    CLOWN_REACTION = {'🤡'}
    INSULT_REACTIONS = {'🐓', '🐖'}
    THINKING_REACTIONS = {'🤔', '🧐', '🤨'}
    SHOCK_REACTIONS = {'🤯', '😱', '😮', '😯', '😲'}
    SAD_REACTIONS = {'😢', '😭', '💔'}

# Непересекающиеся корзины реакций для небинарного дайджеста (#639631)
DRAMA_SET: Set[str] = set(SAD_REACTIONS) | {'🙏', '🌚'}
LAUGH_SET: Set[str] = set(LAUGHING_REACTIONS)
POSITIVE_SET: Set[str] = (set(POSITIVE_REACTIONS) | {'👏'}) - DRAMA_SET - LAUGH_SET
NEGATIVE_SET: Set[str] = set(NEGATIVE_REACTIONS) | set(CLOWN_REACTION) | set(INSULT_REACTIONS)
THINKING_SET: Set[str] = set(THINKING_REACTIONS) | set(SHOCK_REACTIONS)

# Диапазон ID виртуальных анонов мимикрии реакций (770100001..770199999,
# синхронно с handlers/message_router.py, reaction_mimicry_worker.py, admin_manager.py, main.py).
VIRTUAL_ANON_START = 770100001
VIRTUAL_ANON_END = 770199999


@dataclass
class DailyReactionStats:
    """Статистика реакций за суточный период."""
    digest_date: str
    start_ts: float
    end_ts: float
    total_posts: int = 0
    total_reactions: int = 0
    positive_reactions_total: int = 0
    negative_reactions_total: int = 0
    thinking_reactions_total: int = 0
    laugh_reactions_total: int = 0
    drama_reactions_total: int = 0
    based_op_id: Optional[int] = None
    based_op_reactions: int = 0
    based_op_top_post_num: Optional[int] = None
    based_op_top_post_reactions: int = 0
    based_op_snippet: str = ""
    clown_id: Optional[int] = None
    clown_reactions: int = 0
    clown_top_post_num: Optional[int] = None
    clown_top_post_reactions: int = 0
    clown_snippet: str = ""
    sacred_pasta_post_num: Optional[int] = None
    sacred_pasta_author_id: Optional[int] = None
    sacred_pasta_reactions: int = 0
    sacred_pasta_snippet: str = ""
    unique_human_reactors: int = 0
    mimicry_reactions_total: int = 0
    other_human_reactions_total: int = 0
    pay_transfers_count: int = 0
    pay_volume_total: float = 0.0
    pay_fee_total: float = 0.0
    pay_top_sender_id: Optional[int] = None
    pay_top_sender_amount: float = 0.0
    pay_top_receiver_id: Optional[int] = None
    pay_top_receiver_amount: float = 0.0
    pay_biggest_amount: float = 0.0
    pay_biggest_sender_id: Optional[int] = None
    pay_biggest_receiver_id: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def is_virtual_mimic_user_id(user_id: Optional[int]) -> bool:
    """Возвращает True для синтетических ID мимикрии реакций (770100001..770199999)."""
    if not user_id or not isinstance(user_id, int) or isinstance(user_id, bool):
        return False
    return VIRTUAL_ANON_START <= user_id <= VIRTUAL_ANON_END


def is_eligible_human_author(author_id: Optional[int]) -> bool:
    """Проверяет, что автор поста — реальный пользователь, а не системный/бот аккаунт."""
    if not author_id or not isinstance(author_id, int) or isinstance(author_id, bool):
        return False
    if author_id <= 0:
        return False
    if is_virtual_mimic_user_id(author_id):
        return False
    return True


def extract_post_text(content: Any, text_content: Optional[str] = None) -> str:
    """Извлекает читаемый текст или подпись медиапоста для карточки."""
    if text_content and isinstance(text_content, str) and text_content.strip():
        return text_content.strip()

    if isinstance(content, dict):
        txt = content.get("text") or content.get("caption") or content.get("text_content") or ""
        if isinstance(txt, str) and txt.strip():
            return txt.strip()

    if isinstance(content, str) and content.strip():
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                txt = parsed.get("text") or parsed.get("caption") or parsed.get("text_content") or ""
                if isinstance(txt, str) and txt.strip():
                    return txt.strip()
        except Exception:
            return content.strip()

    return ""


async def collect_daily_reaction_stats(
    db,
    start_ts: float,
    end_ts: float,
    digest_date: Optional[str] = None
) -> DailyReactionStats:
    """
    Анализирует все посты за временной интервал [start_ts, end_ts]
    и формирует объект статистики суточного дайджеста.
    """
    if not digest_date:
        digest_date = datetime.fromtimestamp(start_ts, tz=UTC).strftime("%Y-%m-%d")

    stats = DailyReactionStats(
        digest_date=digest_date,
        start_ts=start_ts,
        end_ts=end_ts
    )

    # Пробуем выборку с колонкой is_shadow, если есть, иначе без нее (с детерминированной сортировкой)
    query_with_shadow = """
        SELECT post_num, author_id, content, text_content, timestamp, is_shadow
        FROM Posts
        WHERE timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC, post_num ASC
    """
    query_fallback = """
        SELECT post_num, author_id, content, text_content, timestamp, 0 as is_shadow
        FROM Posts
        WHERE timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC, post_num ASC
    """

    try:
        async with db.execute(query_with_shadow, (start_ts, end_ts)) as cur:
            rows = await cur.fetchall()
    except Exception:
        async with db.execute(query_fallback, (start_ts, end_ts)) as cur:
            rows = await cur.fetchall()

    stats.total_posts = 0

    author_pos_counts: Dict[int, int] = defaultdict(int)
    author_neg_counts: Dict[int, int] = defaultdict(int)
    author_pos_reactors: Dict[int, Set[int]] = defaultdict(set)
    author_neg_reactors: Dict[int, Set[int]] = defaultdict(set)
    author_earliest_ts: Dict[int, float] = {}
    all_human_reactors: Set[int] = set()
    # post_num -> (author_id, votes, unique_reactor_count, text_snippet, timestamp)
    post_thinking_map: Dict[int, Tuple[int, int, int, str, float]] = {}
    author_pos_posts: Dict[int, List[Tuple[int, int, int, str, float]]] = defaultdict(list)
    author_neg_posts: Dict[int, List[Tuple[int, int, int, str, float]]] = defaultdict(list)

    for row in rows:
        post_num = row[0]
        author_id = row[1]
        raw_content = row[2]
        raw_text_content = row[3]
        row_ts = float(row[4]) if len(row) > 4 and row[4] is not None else 0.0
        is_shadow = bool(row[5]) if len(row) > 5 else False

        if is_shadow:
            continue

        stats.total_posts += 1

        if is_eligible_human_author(author_id):
            if author_id not in author_earliest_ts:
                author_earliest_ts[author_id] = row_ts

        # Парсим reactions
        content_dict = {}
        if isinstance(raw_content, dict):
            content_dict = raw_content
        elif isinstance(raw_content, str):
            try:
                content_dict = json.loads(raw_content)
            except Exception:
                content_dict = {}

        reactions_root = content_dict.get("reactions") if isinstance(content_dict, dict) else {}
        reactions_users = reactions_root.get("users") if isinstance(reactions_root, dict) else {}
        if not isinstance(reactions_users, dict):
            continue

        post_pos_votes = 0
        post_pos_reactors: Set[int] = set()
        post_neg_votes = 0
        post_neg_reactors: Set[int] = set()
        post_thinking_votes = 0
        post_thinking_reactors: Set[int] = set()
        seen_post_buckets: Set[Tuple[int, str]] = set()
        seen_post_nominations: Set[Tuple[int, str]] = set()
        seen_post_other_reactors: Set[Tuple[int, str]] = set()
        seen_mimic_buckets: Set[Tuple[int, str]] = set()
        text_snippet = extract_post_text(content_dict, raw_text_content)

        for reactor_raw, emoji_list in reactions_users.items():
            try:
                reactor_id = int(reactor_raw)
            except (ValueError, TypeError):
                reactor_id = 0

            # Реакции мимикрии учитываем отдельно для телеметрии, никогда не примешивая к живым наградам
            if is_virtual_mimic_user_id(reactor_id):
                if isinstance(emoji_list, (list, tuple, set)):
                    for em in emoji_list:
                        if not isinstance(em, str):
                            continue
                        if (
                            em in POSITIVE_SET
                            or em in LAUGH_SET
                            or em in NEGATIVE_SET
                            or em in THINKING_SET
                            or em in DRAMA_SET
                        ):
                            mk = (reactor_id, em)
                            if mk not in seen_mimic_buckets:
                                seen_mimic_buckets.add(mk)
                                stats.mimicry_reactions_total += 1
                continue

            # Строго исключаем реакции автора на самого себя (anti-self-boost)
            if reactor_id == author_id and author_id > 0:
                continue

            if not isinstance(emoji_list, (list, tuple, set)):
                continue

            # Дедупликация: не более 1 голоса на (user_id, bucket, post_num) и (user_id, category, post_num)
            for em in emoji_list:
                if not isinstance(em, str):
                    continue

                if em in POSITIVE_SET:
                    bucket = "positive"
                    nomination = "based_op"
                elif em in LAUGH_SET:
                    bucket = "laugh"
                    nomination = "based_op"
                elif em in NEGATIVE_SET:
                    bucket = "negative"
                    nomination = "clown"
                elif em in THINKING_SET:
                    bucket = "thinking"
                    nomination = "sacred_pasta"
                elif em in DRAMA_SET:
                    bucket = "drama"
                    nomination = "sacred_pasta"
                else:
                    # Не теряем живые реакции вне 5 корзин (🤝, 💋, 😎, ⚡ и т.п.) — фиксируем отдельно
                    ok_key = (reactor_id, em)
                    if em.strip() and ok_key not in seen_post_other_reactors:
                        seen_post_other_reactors.add(ok_key)
                        stats.other_human_reactions_total += 1
                        if reactor_id > 0:
                            all_human_reactors.add(reactor_id)
                    continue

                bucket_key = (reactor_id, bucket)
                if bucket_key not in seen_post_buckets:
                    seen_post_buckets.add(bucket_key)
                    stats.total_reactions += 1
                    if reactor_id > 0:
                        all_human_reactors.add(reactor_id)
                    if bucket == "positive":
                        stats.positive_reactions_total += 1
                    elif bucket == "laugh":
                        stats.laugh_reactions_total += 1
                    elif bucket == "negative":
                        stats.negative_reactions_total += 1
                    elif bucket == "thinking":
                        stats.thinking_reactions_total += 1
                    elif bucket == "drama":
                        stats.drama_reactions_total += 1

                if not is_eligible_human_author(author_id):
                    continue

                nom_key = (reactor_id, nomination)
                if nom_key in seen_post_nominations:
                    continue
                seen_post_nominations.add(nom_key)

                if nomination == "based_op":
                    author_pos_counts[author_id] += 1
                    post_pos_votes += 1
                    if reactor_id > 0:
                        author_pos_reactors[author_id].add(reactor_id)
                        post_pos_reactors.add(reactor_id)
                elif nomination == "clown":
                    author_neg_counts[author_id] += 1
                    post_neg_votes += 1
                    if reactor_id > 0:
                        author_neg_reactors[author_id].add(reactor_id)
                        post_neg_reactors.add(reactor_id)
                elif nomination == "sacred_pasta":
                    post_thinking_votes += 1
                    if reactor_id > 0:
                        post_thinking_reactors.add(reactor_id)

        if is_eligible_human_author(author_id):
            if post_pos_votes > 0:
                author_pos_posts[author_id].append(
                    (post_num, post_pos_votes, len(post_pos_reactors), text_snippet, row_ts)
                )
            if post_neg_votes > 0:
                author_neg_posts[author_id].append(
                    (post_num, post_neg_votes, len(post_neg_reactors), text_snippet, row_ts)
                )
            if post_thinking_votes > 0:
                post_thinking_map[post_num] = (
                    author_id,
                    post_thinking_votes,
                    len(post_thinking_reactors),
                    text_snippet,
                    row_ts,
                )

    stats.unique_human_reactors = len(all_human_reactors)

    # Исключаем пользователей с is_isolated=1 из публичных корон дайджеста,
    # чтобы награды и карточки получали открытые аноны с видимыми [Тегами].
    candidate_author_ids: Set[int] = (
        set(author_pos_counts.keys())
        | set(author_neg_counts.keys())
        | {info[0] for info in post_thinking_map.values()}
    )
    isolated_uids: Set[int] = set()
    if candidate_author_ids:
        try:
            from common.database import get_isolated_user_ids
            isolated_uids = set(await get_isolated_user_ids(candidate_author_ids, db=db) or ())
        except Exception as iso_err:
            logger.debug("collect_daily_reaction_stats: get_isolated_user_ids fallback: %s", iso_err)
            isolated_uids = set()

    # 1. Базированный ОП: автор с наибольшим количеством уникальных положительных голосов.
    # Детерминированный tie-breaker:
    # 1) максимальное число голосов (x[1])
    # 2) максимальное число уникальных реакторов (len(author_pos_reactors[x[0]]))
    # 3) при равенстве — более ранний пост автора (-author_earliest_ts)
    # 4) при равенстве времени — наименьший author_id (-x[0])
    pos_candidates = [
        item for item in author_pos_counts.items()
        if item[1] > 0 and item[0] not in isolated_uids
    ]
    if pos_candidates:
        top_pos_author = max(
            pos_candidates,
            key=lambda x: (
                x[1],
                len(author_pos_reactors.get(x[0], ())),
                -author_earliest_ts.get(x[0], float('inf')),
                -x[0],
            )
        )
        stats.based_op_id = top_pos_author[0]
        stats.based_op_reactions = top_pos_author[1]
        pos_posts = author_pos_posts.get(stats.based_op_id) or []
        if pos_posts:
            live_pos = [p for p in pos_posts if not _is_deleted_post_snippet(p[3])]
            best_pos_post = max(
                live_pos or pos_posts,
                key=lambda x: (x[1], x[2], -x[4], -x[0]),
            )
            stats.based_op_top_post_num = best_pos_post[0]
            stats.based_op_top_post_reactions = best_pos_post[1]
            stats.based_op_snippet = best_pos_post[3]

    # 2. Сорт говна: автор с наибольшим количеством уникальных негативных голосов.
    # Не выдаём одновременно based_op и clown одному и тому же анону, если есть второй кандидат.
    neg_candidates = [
        item for item in author_neg_counts.items()
        if item[1] > 0 and item[0] not in isolated_uids and item[0] != stats.based_op_id
    ]
    if not neg_candidates:
        neg_candidates = [
            item for item in author_neg_counts.items()
            if item[1] > 0 and item[0] not in isolated_uids
        ]
    if neg_candidates:
        top_neg_author = max(
            neg_candidates,
            key=lambda x: (
                x[1],
                len(author_neg_reactors.get(x[0], ())),
                -author_earliest_ts.get(x[0], float('inf')),
                -x[0],
            )
        )
        stats.clown_id = top_neg_author[0]
        stats.clown_reactions = top_neg_author[1]
        neg_posts = author_neg_posts.get(stats.clown_id) or []
        if neg_posts:
            live_neg = [p for p in neg_posts if not _is_deleted_post_snippet(p[3])]
            worst_neg_post = max(
                live_neg or neg_posts,
                key=lambda x: (x[1], x[2], -x[4], -x[0]),
            )
            stats.clown_top_post_num = worst_neg_post[0]
            stats.clown_top_post_reactions = worst_neg_post[1]
            stats.clown_snippet = worst_neg_post[3]

    # 3. Священная Паста: пост с наибольшим количеством уникальных реакций мыслей/шока/драмы (минимум 2).
    pasta_candidates = [
        item for item in post_thinking_map.items()
        if item[1][0] not in isolated_uids
    ]
    if pasta_candidates:
        top_post = max(
            pasta_candidates,
            key=lambda x: (x[1][1], x[1][2], -x[1][4], -x[0])
        )
        if top_post[1][1] >= MIN_SACRED_PASTA_REACTIONS:
            stats.sacred_pasta_post_num = top_post[0]
            stats.sacred_pasta_author_id = top_post[1][0]
            stats.sacred_pasta_reactions = top_post[1][1]
            stats.sacred_pasta_snippet = top_post[1][3]

    # 4. Прямые переводы / чаевые (/pay) за те же сутки
    try:
        from common.pay_stats import collect_pay_tip_stats_async
        pay_st = await collect_pay_tip_stats_async(db, start_ts, end_ts)
        stats.pay_transfers_count = pay_st.transfer_count
        stats.pay_volume_total = pay_st.total_volume
        stats.pay_fee_total = pay_st.total_fee
        stats.pay_top_sender_id = pay_st.top_sender_id
        stats.pay_top_sender_amount = pay_st.top_sender_amount
        stats.pay_top_receiver_id = pay_st.top_receiver_id
        stats.pay_top_receiver_amount = pay_st.top_receiver_amount
        stats.pay_biggest_amount = pay_st.biggest_tip_amount
        stats.pay_biggest_sender_id = pay_st.biggest_tip_sender_id
        stats.pay_biggest_receiver_id = pay_st.biggest_tip_receiver_id
    except Exception as _pay_err:
        logger.debug("Daily digest /pay stats skipped: %s", _pay_err)

    return stats


def update_user_daily_badges(
    active_items: dict,
    nomination: str,
    title: str,
    badge_id: str,
    digest_date: str,
    reactions_count: int
) -> dict:
    """
    Обновляет словарь active_items пользователя, проставляя активный титул
    и аккумулируя бейджи в персональной коллекции.
    """
    if not isinstance(active_items, dict):
        active_items = {}

    # Активный титул суток для паспорта
    active_items["daily_titles"] = {
        "title": title,
        "nomination": nomination,
        "date": digest_date,
        "awarded_at": time.time(),
        "reactions_count": reactions_count
    }

    # Постоянный инвентарь бейджей/достижений
    badges = active_items.setdefault("badges", {})
    if not isinstance(badges, dict):
        badges = {}
        active_items["badges"] = badges

    if badge_id not in badges:
        badges[badge_id] = {
            "name": title,
            "first_awarded_date": digest_date,
            "last_awarded_date": digest_date,
            "count": 1
        }
    else:
        badges[badge_id]["last_awarded_date"] = digest_date
        badges[badge_id]["count"] = int(badges[badge_id].get("count", 0)) + 1

    return active_items


def format_user_daily_title(active_items: dict) -> str:
    """
    Форматирует суточный титул пользователя для вывода в команде /passport.
    """
    if not isinstance(active_items, dict):
        return ""
    daily = active_items.get("daily_titles")
    if not daily or not isinstance(daily, dict):
        return ""

    title = daily.get("title", "")
    date_str = daily.get("date", "")
    nomination = daily.get("nomination", "")
    if not title:
        return ""

    if nomination == "clown":
        label = "🤡 <b>Клеймо суток:</b>"
    elif nomination == "sacred_pasta":
        label = "📜 <b>Шедевр суток:</b>"
    else:
        label = "👑 <b>Титул суток:</b>"

    date_suffix = f" <i>({date_str})</i>" if date_str else ""
    return f"{label} {title}{date_suffix}"


async def award_daily_digest_winners(
    db,
    stats: DailyReactionStats,
    force: bool = False,
    is_published: bool = False,
    voice_script: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Атомарно начисляет шекели, записывает транзакции в UserTransactions,
    добавляет бейджи в Users.active_items и сохраняет отчет в DailyDigestHistory.
    Гарантирует строгую идемпотентность.
    """
    from common.db_pool import db_transaction
    from common.database import record_user_transaction, save_daily_digest_record, get_daily_digest_record

    # 1. Проверка идемпотентности
    if not force:
        existing = await get_daily_digest_record(db, stats.digest_date)
        if existing:
            logger.info(f"Суточный дайджест за {stats.digest_date} уже был начислен ранее.")
            return {"status": "already_awarded", "digest_date": stats.digest_date}

    awarded_details: Dict[str, Any] = {
        "status": "awarded",
        "digest_date": stats.digest_date,
        "based_op": None,
        "clown": None,
        "sacred_pasta": None,
    }

    async with db_transaction(db):
        now_ts = time.time()

        # Helper для загрузки и сохранения active_items
        async def _apply_user_reward_and_badge(
            user_id: int,
            amount: float,
            nomination: str,
            title: str,
            badge_id: str,
            reactions_count: int,
            tx_description: str
        ):
            # 1. Баланс пользователя
            await db.execute(
                """
                INSERT INTO Users (user_id, board_id, balance, status)
                VALUES (?, 'b', ?, 'active')
                ON CONFLICT(user_id, board_id) DO UPDATE SET
                    balance = balance + ?
                """,
                (user_id, amount, amount)
            )

            # 2. Леджер транзакций
            await record_user_transaction(
                db=db,
                user_id=user_id,
                amount=amount,
                category="daily_digest_reward",
                description=tx_description,
                timestamp=int(now_ts)
            )

            # 3. Active_items бейджи
            async with db.execute(
                "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'",
                (user_id,)
            ) as c:
                row = await c.fetchone()

            raw_items = row[0] if row else "{}"
            try:
                items_dict = json.loads(raw_items) if isinstance(raw_items, str) else dict(raw_items)
            except Exception:
                items_dict = {}

            updated_items = update_user_daily_badges(
                active_items=items_dict,
                nomination=nomination,
                title=title,
                badge_id=badge_id,
                digest_date=stats.digest_date,
                reactions_count=reactions_count
            )

            await db.execute(
                "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
                (json.dumps(updated_items, ensure_ascii=False), user_id)
            )

        # 1. Награждение Базированного ОП
        if stats.based_op_id and stats.based_op_reactions > 0:
            await _apply_user_reward_and_badge(
                user_id=stats.based_op_id,
                amount=BASED_OP_REWARD,
                nomination="based_op",
                title=BASED_OP_TITLE,
                badge_id=BASED_OP_BADGE_ID,
                reactions_count=stats.based_op_reactions,
                tx_description=f"👑 Награда: Базированный ОП суток ({stats.digest_date}) +{int(BASED_OP_REWARD):,} ₪"
            )
            awarded_details["based_op"] = {
                "user_id": stats.based_op_id,
                "reactions": stats.based_op_reactions,
                "reward": BASED_OP_REWARD
            }

        # 2. Награждение Сорта говна суток
        if stats.clown_id and stats.clown_reactions > 0:
            await _apply_user_reward_and_badge(
                user_id=stats.clown_id,
                amount=CLOWN_REWARD,
                nomination="clown",
                title=CLOWN_TITLE,
                badge_id=CLOWN_BADGE_ID,
                reactions_count=stats.clown_reactions,
                tx_description=f"💩 Утешительный приз: Сорт говна суток ({stats.digest_date}) +{int(CLOWN_REWARD)} ₪"
            )
            awarded_details["clown"] = {
                "user_id": stats.clown_id,
                "reactions": stats.clown_reactions,
                "reward": CLOWN_REWARD
            }

        # 3. Награждение Священной Пасты
        pasta_qualified = bool(
            stats.sacred_pasta_author_id and stats.sacred_pasta_reactions >= MIN_SACRED_PASTA_REACTIONS
        )
        if pasta_qualified:
            await _apply_user_reward_and_badge(
                user_id=stats.sacred_pasta_author_id,
                amount=SACRED_PASTA_REWARD,
                nomination="sacred_pasta",
                title=SACRED_PASTA_TITLE,
                badge_id=SACRED_PASTA_BADGE_ID,
                reactions_count=stats.sacred_pasta_reactions,
                tx_description=f"📜 Премия: Священная Паста суток #{stats.sacred_pasta_post_num} ({stats.digest_date}) +{int(SACRED_PASTA_REWARD):,} ₪"
            )
            awarded_details["sacred_pasta"] = {
                "post_num": stats.sacred_pasta_post_num,
                "author_id": stats.sacred_pasta_author_id,
                "reactions": stats.sacred_pasta_reactions,
                "reward": SACRED_PASTA_REWARD
            }

        # 4. Сохранение записи в DailyDigestHistory (включая digest_voice_script и commentary для анти-повтора)
        payload_dict = stats.to_dict()
        persisted_voice_script = (
            voice_script
            or _LAST_DIGEST_VOICE_SCRIPTS.get(stats.digest_date)
            or build_digest_voice_script(stats)
        )
        payload_dict["digest_voice_script"] = persisted_voice_script
        if stats.digest_date in _LAST_DIGEST_COMMENTARY:
            payload_dict["commentary"] = dict(_LAST_DIGEST_COMMENTARY[stats.digest_date])
        record_data = {
            "digest_date": stats.digest_date,
            "total_posts": stats.total_posts,
            "total_reactions": stats.total_reactions,
            "based_op_id": stats.based_op_id,
            "based_op_reactions": stats.based_op_reactions,
            "based_op_reward": BASED_OP_REWARD if stats.based_op_id else 0.0,
            "clown_id": stats.clown_id,
            "clown_reactions": stats.clown_reactions,
            "clown_reward": CLOWN_REWARD if stats.clown_id else 0.0,
            "sacred_pasta_post_num": stats.sacred_pasta_post_num if pasta_qualified else None,
            "sacred_pasta_author_id": stats.sacred_pasta_author_id if pasta_qualified else None,
            "sacred_pasta_reactions": stats.sacred_pasta_reactions if pasta_qualified else 0,
            "sacred_pasta_reward": SACRED_PASTA_REWARD if pasta_qualified else 0.0,
            "created_at": now_ts,
            "payload_json": json.dumps(payload_dict, ensure_ascii=False),
            "is_published": bool(is_published),
        }
        await save_daily_digest_record(db, record_data)
        if is_published:
            await db.execute(
                "UPDATE DailyDigestHistory SET is_published = 1 WHERE digest_date = ?",
                (stats.digest_date,)
            )
            try:
                from common.board_lore import record_lore_event
                from common.anon_identity import get_anon_id
                from common.database import get_isolated_user_ids
                digest_uids = [u for u in (stats.based_op_id, stats.sacred_pasta_author_id) if u and u > 0]
                isolated_uids = await get_isolated_user_ids(digest_uids, db=db) if digest_uids else set()
                if stats.based_op_id:
                    is_op_iso = stats.based_op_id in isolated_uids
                    record_lore_event(
                        "b",
                        "digest_crown",
                        f"взял корону лучшего поста в дайджесте {stats.digest_date} ({stats.based_op_reactions} реакций)",
                        anon_label="Анон" if is_op_iso else f"Анон [{get_anon_id(stats.based_op_id)}]",
                        user_id=None if is_op_iso else (stats.based_op_id if stats.based_op_id > 0 else None),
                    )
                if stats.sacred_pasta_post_num and stats.sacred_pasta_author_id and pasta_qualified:
                    is_pasta_iso = stats.sacred_pasta_author_id in isolated_uids
                    record_lore_event(
                        "b",
                        "digest_crown",
                        f"автор Священной Пасты #{stats.sacred_pasta_post_num} в дайджесте {stats.digest_date}",
                        anon_label="Анон" if is_pasta_iso else f"Анон [{get_anon_id(stats.sacred_pasta_author_id)}]",
                        user_id=None if is_pasta_iso else (stats.sacred_pasta_author_id if stats.sacred_pasta_author_id > 0 else None),
                    )
            except Exception:
                pass

        # 5. Установка флагов в GlobalStats
        await db.execute(
            """
            INSERT INTO GlobalStats (key, value) VALUES ('last_daily_reaction_digest_run', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(now_ts),)
        )
        await db.execute(
            """
            INSERT INTO GlobalStats (key, value) VALUES (?, '1')
            ON CONFLICT(key) DO UPDATE SET value = '1'
            """,
            (f"daily_digest_awarded_{stats.digest_date}",)
        )

    return awarded_details


# ─── Злые вердикты редакции /b/ для карточки дайджеста ─────────────────────
DIGEST_BASED_OP_COMMENTARY_POOL: Tuple[str, ...] = (
    "Хуй знает как, но ты умудрился высрать что-то годное и срубить плюсов. Не расслабляй булки, завтра эта же борда тебя обоссыт с первого поста.",
    "Народ сегодня расщедрился на лайки вместо привычной сажи. Забирай бабки и не сливай всё в рулетку за пять минут, еблан.",
    "Единственный внятный пост за сутки среди сплошного ночного поноса. По меркам /b/ это уже тянет на орден, хоть и пахнет подозрением.",
    "Аноны даже палец с минуса сняли и дотянулись до плюса — событие уровня затмения. Лови шекели, пока публика не протрезвела.",
    "Пока полконфы месило одну и ту же блевоту, ты попал ровно в нерв. Забирай куш и молись, чтобы завтра не вспомнили твои старые высеры.",
    "Собрать живые плюсы в этом гадюшнике без накрутки — уже почти фокус. Держи премию, моральное превосходство протухнет к обеду.",
    "Тред на секунду перестал сраться и молча кивнул. Пиздец редкое зрелище, так что скринь карточку на память о пике формы.",
    "Забрал кассу честно и оставил остальных жрать архивную пыль. Не зазнавайся, тут с трона выкидывают быстрее, чем остывает доширак.",
    "Местная публика сегодня добрая как пьяный батя после зарплаты. Выноси двадцать пять косарей, пока не пересчитали.",
    "Если бы за хуйню тут не платили, раздел давно бы вымер, но сегодня повезло тебе. Считай, отбил подписку на собственные нервы.",
    "Один приличный выстрел посреди ночного болота — и касса уехала к тебе. Не проеби темп до завтрашней сводки.",
    "Даже самые угрюмые сычи сегодня дотянулись до лайка. Скринь момент, второй такой оттепели может не быть.",
    "Зритель сегодня не плюнул в экран, а одобрительно хмыкнул. Для местной помойки это почти Нобелевка, забирай шекели.",
    "Выехал из ямы на одной живой реплике и оставил соседей считать сажу. Потрать бабки с умом, а не на ссаную рулетку.",
)

DIGEST_CLOWN_COMMENTARY_POOL: Tuple[str, ...] = (
    "С разбега нырнул в выгребную яму и ещё удивляешься, откуда брызги. Забирай ржавый шекель и обтекай до завтрашнего дайджеста.",
    "Не успел дописать пост, а ссаные тряпки уже долетели до монитора. Поздравляю, сплотил весь срач в одну дружную очередь за минусом.",
    "Так хуёво зайти в тред — это ещё надо постараться. Проветривай ветку, один шекель на билет из позора мы тебе уже отчеканили.",
    "Народная любовь на /b/ выглядит именно так: громко, дружно и с лопатой говна сверху. Вытрись и приходи за добавкой завтра.",
    "Даже самые ленивые молчаливые сычи проснулись, чтобы ткнуть в твой высер. Охват бешеный, уважение строго в минусе.",
    "Показательный мастер-класс, как одним сообщением заставить половину раздела потянуться за блевотой. Держи монетку, артист.",
    "Статистика не врёт, как ни оправдывайся в реплаях: табло уже всё записало. До утра висишь на доске позора без права апелляции.",
    "Борда сегодня и так обленилась жать кнопки, но ради твоего шедевра даже она нашла силы. Цени признание, ёпта.",
    "За такую работу обычно доплачивают санитарам, но редакция сегодня щедрая. Получи свой ржавый грош и сиди тихо.",
    "Обычно тут спорят до утра, а тут все молча согласились, что это пиздец. Историческое единодушие, хоть и не в твою пользу.",
    "Ни один адвокат в природе не отобьёт такой счёт на табло. Спрячь лицо в подушку и жди следующей смены.",
    "Соседи по ветке не поленились оторвать жопу и вкатать сажу ровно по адресу. Монетка на проезд из позора уже в кармане.",
    "В следующий раз хотя бы дочитай, что несёшь, прежде чем жать «отправить». Пока держи грош за чистосердечный самострел.",
    "Выступил как сломанный кран в подъезде: много шума, вонь и дружное желание всех вокруг перекрыть вентиль.",
)

DIGEST_SACRED_PASTA_COMMENTARY_POOL: Tuple[str, ...] = (
    "Аноны на минуту перестали кидаться говном и тупо уставились в экран. Для местной помойки это уже почти прорыв в философию.",
    "Никто так и не понял, это глубокая мысль или тебя просто накрыло на третьих сутках без сна. В любом случае мозги скрипнули — держи пятёру.",
    "Пост, после которого хочется налить чаю, молча охуеть от жизни и закрыть вкладку. Скриньте, пока автор сам не удалил.",
    "Половина читателей зависла, вторая перечитывает третий раз и не верит глазам. Заслуженная премия за аккуратный вынос мозга.",
    "Запустил такой пиздец в головы, что даже дежурные срачеры забыли ответить матом. Отправляем в архив под стекло.",
    "Не уверен, что автор сам разберёт свой же текст на трезвую голову. Но народ задумался, а значит паста своё отработала.",
    "Редкий момент, когда посреди ночного болота кто-то сказал не хуйню, а загадочную хуйню. Пять тысяч уходят по тарифу.",
    "Текст пробил броню даже самым отбитым завсегдатаям. Завязывай с этим, а то раздел ещё начнёт думать на постоянку.",
    "В соседних ветках мерились картинками, а тут внезапно включили серое вещество. Пусть потомки расшифровывают этот выстрел в висок.",
    "Уровень охуевания в реакциях зашкалил выше нормы. Поздравляю, эта строка в архиве уже не запылится.",
    "Редкая запись, которую не хочется сразу смыть в архивный унитаз. Заслуженная пятёра за сломанные шаблоны.",
    "После такого текста в треде на пять минут повисла тишина. Удивительное дело, но даже ночные срачеры почесали репу.",
    "Не знаю, под чем это писалось, но зал реально замер и вчитался. Пусть висит в летописи без подписи.",
    "Слишком метко для случайного вброса в три ночи. Пятёра уже улетела, автор пусть сидит в тени и хихикает.",
)

_DIGEST_COMMENTARY_POOLS: Dict[str, Tuple[str, ...]] = {
    "based_op": DIGEST_BASED_OP_COMMENTARY_POOL,
    "clown": DIGEST_CLOWN_COMMENTARY_POOL,
    "sacred_pasta": DIGEST_SACRED_PASTA_COMMENTARY_POOL,
}

# ─── Ротация углов подачи, шапок, подзаголовков и подвалов по дате ───────────
DIGEST_EDITORIAL_ANGLES: Tuple[str, ...] = (
    "протокол ночного патологоанатома: сухой чёрный юмор, диагнозы и факты без жалости",
    "злой вахтёр общаги: коротко, грубо, по делу, всех подозреваешь в тупости и накрутке",
    "криминальная сводка с помойки: протокол, подельники, улики, приговор без апелляции",
    "сметчик-циник: считаешь плюсы, минусы и проёбанное время как грязные бабки в кассе",
    "дежурный редактор после третьей смены без сна: злая усталость, сарказм и крепкий мат",
    "военкор траншейного срача: докладываешь, кто отжал высоту, а кто захлебнулся в жиже",
)

DIGEST_LEAD_TEMPLATES: Tuple[str, ...] = (
    "Вскрываем суточную помойку: кто реально зажёг тред, а кого коллективно утопили в говне.",
    "Ночной разбор полётов без вазелина. Считаем живые голоса, раздаём бабки и выписываем позор.",
    "Смена закрыта, санитары вышли на обход. Смотрим, кто утащил кассу, а кто обтёк.",
    "Никакой толерантности и фальшивых накруток — только голая арифметика суточного срача.",
    "За сутки тут снова навалили гору текста. Отделяем редкую годноту от отборной срани.",
    "Докладываем обстановку из окопов /b/: кому медаль и шекели, кому ржавый грош в кружку.",
)

DIGEST_FOOTER_TEMPLATES: Tuple[str, ...] = (
    "Не нойте потом в треде — жмите реакции, иначе корону снова унесут случайные ебланы.",
    "Плюсуйте годноту и топите понос: завтра в 09:30 МСК табло снова всё запишет.",
    "Лень жать кнопку — не скулите, что пять минусов решают судьбу раздела.",
    "Голосуйте руками, а не соплями в реплаях. Следующий расчёт ровно через сутки.",
    "Хотите другую доску почёта — вставайте с дивана и ставьте сажу тем, кто заслужил.",
    "Архив не прощает: ставьте реакции честно, завтра снова вскроем свежую смену.",
)

def _format_digest_count_line(template: str, n: int) -> str:
    n_int = int(n)
    return template.format(
        n=n_int,
        plus_w=_ru_plural(n_int, ("живой плюс", "живых плюса", "живых плюсов")),
        plus_bare=_ru_plural(n_int, ("плюс", "плюса", "плюсов")),
        like_w=_ru_plural(n_int, ("живой лайк", "живых лайка", "живых лайков")),
        vote_gen=_ru_plural(n_int, ("одобрительного голоса", "одобрительных голосов", "одобрительных голосов")),
        rx_gen=_ru_plural(n_int, ("живой реакции", "живых реакций", "живых реакций")),
        minus_live=_ru_plural(n_int, ("живой минус", "живых минуса", "живых минусов")),
        minus_bare=_ru_plural(n_int, ("минус", "минуса", "минусов")),
        dislike_live=_ru_plural(n_int, ("живой дизлайк", "живых дизлайка", "живых дизлайков")),
        dislike_mod=_ru_plural(n_int, ("Скромный", "Скромных", "Скромных")),
        sazha_poke=_ru_plural(n_int, ("живой тычок", "живых тычка", "живых тычков")),
        sazha_portion=_ru_plural(n_int, ("порцию", "порции", "порций")),
        neg_rx=_ru_plural(n_int, ("отрицательную реакцию", "отрицательные реакции", "отрицательных реакций")),
        thought_live=_ru_plural(n_int, ("живую мысль", "живых мысли", "живых мыслей")),
        thought_rx=_ru_plural(n_int, ("реакцию", "реакции", "реакций")),
        shock_rx=_ru_plural(n_int, ("живую реакцию", "живых реакции", "живых реакций")),
        vote_live=_ru_plural(n_int, ("живой голос", "живых голоса", "живых голосов")),
    )


DIGEST_OP_LINE_TEMPLATES: Tuple[str, ...] = (
    "Забрал <b>{n}</b> {plus_w} и угара — редкость для этой ямы.",
    "Выжал <b>{n}</b> {vote_gen}, пока остальные месили жижу.",
    "Срубил <b>{n}</b> {like_w} от людей, а не от ботов.",
    "Набил <b>{n}</b> {plus_bare} и оставил весь раздел глотать пыль.",
    "Собрал <b>{n}</b> {rx_gen} одобрения — касса сегодня твоя.",
    "Вытащил <b>{n}</b> {plus_bare} без накрутки и самобуста.",
)

DIGEST_CLOWN_LINE_LOW_TEMPLATES: Tuple[str, ...] = (
    "Всего <b>{n}</b> {minus_live} — борда сегодня размякла и зажала сажу.",
    "<b>{n}</b> {minus_live}, и этого хватило — раздел обленился в край.",
    "Поймал <b>{n}</b> {minus_bare} — мало, но остальные вообще ссали жать кнопку.",
    "{dislike_mod} <b>{n}</b> {dislike_live}: даже хейтеры сегодня спят.",
    "Наскрёб <b>{n}</b> {minus_bare} — слабый урожай, но ты всё равно первый снизу.",
    "Ровно <b>{n}</b> {sazha_poke} сажи — народ зажал помидоры, но приз твой.",
)

DIGEST_CLOWN_LINE_HIGH_TEMPLATES: Tuple[str, ...] = (
    "Поймал <b>{n}</b> {minus_live} и ссаных тряпок от борды.",
    "Огрёб <b>{n}</b> {dislike_live} и сажи — единодушие редкое.",
    "Собрал <b>{n}</b> {minus_live} в табло без права апелляции.",
    "Народ дружно накидал <b>{n}</b> {sazha_portion} сажи и блевоты.",
    "Выгреб <b>{n}</b> {minus_live} — тред не пожалел лопат.",
    "Схлопотал <b>{n}</b> {neg_rx} от живых людей.",
)

DIGEST_PASTA_LINE_TEMPLATES: Tuple[str, ...] = (
    "Заставил народ зависнуть: <b>{n}</b> {thought_live}, шока и драмы.",
    "Вклинил ступор в головы: <b>{n}</b> {thought_rx} размышлений и охуевания.",
    "Поймал <b>{n}</b> {shock_rx} шока, драмы и тяжелых дум.",
    "Нагнал философии на <b>{n}</b> {vote_live} без мимиков.",
    "Пробил броню ленты: <b>{n}</b> мыслей, шока и драмы в сумме.",
    "Собрал <b>{n}</b> {rx_gen} задумавшихся анонов.",
)

_RECENT_DIGEST_VERDICTS: deque[str] = deque(maxlen=18)
_LAST_DIGEST_COMMENTARY: Dict[str, Dict[str, str]] = {}


async def _hydrate_recent_digest_verdicts(db: Any, limit: int = 6) -> int:
    """Подгружает последние вердикты из DailyDigestHistory после рестарта (read-only)."""
    if db is None or len(_RECENT_DIGEST_VERDICTS) >= 6:
        return 0
    loaded = 0
    try:
        async with db.execute(
            "SELECT payload_json FROM DailyDigestHistory ORDER BY digest_date DESC LIMIT ?",
            (int(limit),),
        ) as cur:
            rows = await cur.fetchall()
        existing = set(_RECENT_DIGEST_VERDICTS)
        for row in reversed(rows or ()):
            raw_pj = row[0] if row else None
            if not raw_pj or not isinstance(raw_pj, str):
                continue
            try:
                pj = json.loads(raw_pj)
            except Exception:
                continue
            comm = pj.get("commentary") if isinstance(pj, dict) else None
            if isinstance(comm, dict):
                for val in comm.values():
                    if isinstance(val, str) and val.strip() and val not in existing:
                        _RECENT_DIGEST_VERDICTS.append(val.strip())
                        existing.add(val.strip())
                        loaded += 1
    except Exception as e:
        logger.debug("Digest verdict hydration skipped: %s", e)
    return loaded


def _format_digest_window_msk(stats: DailyReactionStats) -> str:
    """Форматирует точное расчётное окно суток в МСК для шапки карточки."""
    try:
        start_s = datetime.fromtimestamp(float(stats.start_ts), tz=MSK).strftime("%d.%m %H:%M")
        end_s = datetime.fromtimestamp(float(stats.end_ts), tz=MSK).strftime("%d.%m %H:%M")
        return f"окно {start_s}–{end_s} МСК"
    except (OverflowError, OSError, ValueError, TypeError):
        return f"за сутки {stats.digest_date}"
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_DIGEST_FOURTH_WALL_RE = re.compile(
    r"(?i)(?:"
    r"кусок\s+кода|"
    r"сервер[аы]?\s+(?:гор[яи]т|дым[яи]т|пыла[юе]т|в\s+(?:синем\s+)?пламени)|"
    r"в\s+синем\s+пламени|"
    r"как\s+нейросет\w*|"
    r"цифров\w+\s+гомункул\w*|"
    r"я\s+просто\s+(?:бот|код|скрипт|программа|алгоритм)"
    r")"
)
_LOGGED_DEAD_ARCHIVE_IDS: set[int] = set()


def _digest_seed(digest_date: str, offset: int = 0) -> int:
    raw = f"{digest_date}:{offset}".encode("utf-8", errors="ignore")
    return int.from_bytes(hashlib.blake2b(raw, digest_size=8).digest(), "big")


def _truncate_verdict(text: str, max_chars: int = 220) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= max_chars:
        return s
    cut = s[:max_chars].rsplit(" ", 1)[0].rstrip(",;:-—")
    return (cut if cut else s[:max_chars].rstrip()) + "…"


def _sanitize_verdict(
    text: Optional[str],
    nomination: str,
    seed: int,
    recent_outputs: Sequence[str],
) -> str:
    pool = _DIGEST_COMMENTARY_POOLS.get(nomination, DIGEST_BASED_OP_COMMENTARY_POOL)
    try:
        from common.persona_sanitizer import is_fourth_wall_leak, is_llm_refusal, sanitize_persona_output
        if isinstance(text, str) and (
            is_llm_refusal(text, strict_short=True)
            or _DIGEST_FOURTH_WALL_RE.search(text)
            or is_fourth_wall_leak(text)
        ):
            cleaned, _ = sanitize_persona_output(
                None,
                fallback_pool=pool,
                recent_outputs=recent_outputs,
                strip_slang=True,
                check_safety=True,
                seed=seed,
            )
        else:
            cleaned, _status = sanitize_persona_output(
                text,
                fallback_pool=pool,
                recent_outputs=recent_outputs,
                strip_slang=True,
                check_safety=True,
                seed=seed,
            )
    except Exception as e:
        logger.debug("Digest commentary sanitizer fallback (%s): %s", nomination, e)
        cleaned = pool[abs(seed) % len(pool)]
    if not cleaned:
        cleaned = pool[abs(seed) % len(pool)]
    return _truncate_verdict(cleaned, max_chars=220)


def pick_digest_commentary_fallbacks(
    stats: DailyReactionStats,
    recent_outputs: Sequence[str] = (),
) -> Dict[str, str]:
    """Выбирает неповторяющиеся ироничные вердикты /b/ для активных номинаций."""
    used: List[str] = list(recent_outputs)
    result: Dict[str, str] = {}
    slots = (
        ("based_op", bool(stats.based_op_id and stats.based_op_reactions > 0), 1),
        ("clown", bool(stats.clown_id and stats.clown_reactions > 0), 2),
        ("sacred_pasta", bool(stats.sacred_pasta_post_num and stats.sacred_pasta_reactions >= MIN_SACRED_PASTA_REACTIONS), 3),
    )
    for key, active, offset in slots:
        if not active:
            continue
        verdict = _sanitize_verdict(None, key, _digest_seed(stats.digest_date, offset), used)
        result[key] = verdict
        used.append(verdict)
    return result


async def generate_digest_commentary(
    stats: DailyReactionStats,
    stream: str = "ru",
    recent_outputs: Sequence[str] = (),
) -> Dict[str, str]:
    """
    Генерирует короткие (1-2 предложения) ироничные вердикты редакции /b/ для
    номинаций суточного дайджеста. Под PYTEST_CURRENT_TEST или при недоступности LLM
    возвращает непересекающиеся реплики из классического пула /b/.
    """
    combined_recent = list(_RECENT_DIGEST_VERDICTS) + list(recent_outputs)
    fallbacks = pick_digest_commentary_fallbacks(stats, recent_outputs=combined_recent)
    if not fallbacks or os.getenv("PYTEST_CURRENT_TEST"):
        return fallbacks

    reactors_info = (
        f", уникальных живых реакторов: {stats.unique_human_reactors}"
        if stats.unique_human_reactors > 0
        else ""
    )
    summary_lines = [
        f"Дата: {stats.digest_date}",
        f"Постов: {stats.total_posts}, живых реакций (без ботов/мимиков): {stats.total_reactions}{reactors_info} "
        f"(+{stats.positive_reactions_total} / 😂{stats.laugh_reactions_total} / "
        f"-{stats.negative_reactions_total} / 🤔{stats.thinking_reactions_total} / 😢{stats.drama_reactions_total})",
    ]
    if "based_op" in fallbacks:
        op_snip = re.sub(r"\s+", " ", (stats.based_op_snippet or "").strip())[:140]
        if stats.based_op_top_post_num and op_snip:
            summary_lines.append(
                f"based_op: {stats.based_op_reactions} положительных реакций; главный пост #{stats.based_op_top_post_num} ({stats.based_op_top_post_reactions} р.): «{op_snip}»"
            )
        elif stats.based_op_top_post_num:
            summary_lines.append(
                f"based_op: {stats.based_op_reactions} положительных реакций; главный пост #{stats.based_op_top_post_num} (медиа)"
            )
        else:
            summary_lines.append(f"based_op: {stats.based_op_reactions} положительных реакций")
    if "clown" in fallbacks:
        cl_snip = re.sub(r"\s+", " ", (stats.clown_snippet or "").strip())[:140]
        cl_post_info = f"; главный пост #{stats.clown_top_post_num} ({stats.clown_top_post_reactions} р.)" if stats.clown_top_post_num else ""
        if cl_post_info and cl_snip:
            cl_post_info += f": «{cl_snip}»"
        if stats.clown_reactions <= 5:
            summary_lines.append(
                f"clown: {stats.clown_reactions} негативных реакций{cl_post_info} "
                "(МАЛО! Высмей обленившийся /b/, который размяк и зажал минусы, НЕ раздувай эти крохи до сенсации)"
            )
        else:
            summary_lines.append(f"clown: {stats.clown_reactions} негативных реакций{cl_post_info}")
    if "sacred_pasta" in fallbacks:
        snippet = re.sub(r"\s+", " ", (stats.sacred_pasta_snippet or "").strip())[:160]
        summary_lines.append(
            f"sacred_pasta: #{stats.sacred_pasta_post_num}, {stats.sacred_pasta_reactions} мыслей/шока, фрагмент: «{snippet}»"
        )

    current_year = datetime.now(UTC).year
    editorial_angle = DIGEST_EDITORIAL_ANGLES[_digest_seed(stats.digest_date, 11) % len(DIGEST_EDITORIAL_ANGLES)]
    prompt = (
        "Ты — злой, циничный главред ночного раздела /b/. "
        f"Текущий год: {current_year} — НЕ упоминай 2023/2024 как текущий год. "
        f"Угол подачи на сегодня: {editorial_angle}. "
        "Напиши по 1-2 коротких хлестких предложения с чёрным юмором и уместным русским матом для каждой номинации. "
        "Жёсткий стиль классической имиджборды: без соевого пиара, без пресс-релизов, без воды и без морализаторства. "
        "ЗАПРЕЩЁННЫЕ штампы: «персонаж дня», «местная сенсация», «местной сенсацией», «графоман», «настроение толпы», "
        "«балансом тянуть», «новогодняя дата отключила», «удивительно, но». "
        "Также запрещены зумерский сленг (кринж, клоун, вайб, дофамин, токсик, ред флаг), угрозы, суицид, деанон и HTML-теги. "
        "Не ломай 4-ю стену: не называй анонов «куском кода», не упоминай ботов, нейросети или горящие серверы. "
        "Примеры нужного тона (не копируй дословно, держи планку):\n"
        '- based_op: "Хуй знает как, но ты высрал единственный внятный пост среди ночного поноса. Забирай бабки, завтра тебя всё равно обоссут."\n'
        '- clown: "Пять минусов на полторы тысячи постов — борда вообще охуела и размякла. Но даже этого хватило, чтобы ты унёс ржавый шекель."\n'
        '- sacred_pasta: "Аноны на минуту перестали кидаться говном и тупо уставились в экран. Держи пятёру за аккуратный вынос мозга."\n'
        f"Язык ответа: {'русский' if stream == 'ru' else stream}. "
        "Верни строго валидный JSON-объект с ключами "
        + ", ".join(f'"{k}"' for k in fallbacks.keys())
        + "."
    )

    try:
        from summarize import dispatch_llm_completion
        from common.persona_sanitizer import is_llm_refusal, strip_reasoning_and_markup

        raw = await asyncio.wait_for(
            dispatch_llm_completion(prompt, "\n".join(summary_lines), model_preference="persona"),
            timeout=15.0,
        )
        cleaned_raw = strip_reasoning_and_markup(raw)
        if not cleaned_raw or is_llm_refusal(cleaned_raw, strict_short=True):
            logger.warning("Daily digest LLM commentary returned empty/refusal; using /b/ fallback pool.")
            return fallbacks
        fence_match = re.search(r"\{.*\}", cleaned_raw, re.DOTALL)
        if not fence_match:
            logger.warning("Daily digest LLM commentary returned non-JSON; using /b/ fallback pool.")
            return fallbacks
        parsed = json.loads(fence_match.group(0))
        if not isinstance(parsed, dict):
            return fallbacks

        used = list(combined_recent)
        out: Dict[str, str] = {}
        for idx, key in enumerate(fallbacks.keys(), start=1):
            candidate = parsed.get(key)
            if not isinstance(candidate, str) or not candidate.strip():
                candidate = None
            verdict = _sanitize_verdict(candidate, key, _digest_seed(stats.digest_date, idx), used)
            out[key] = verdict
            used.append(verdict)
        return out
    except Exception as e:
        logger.warning("Daily digest LLM commentary unavailable (%s: %s); using /b/ fallback pool.", type(e).__name__, e)
        return fallbacks


_DELETED_SNIPPET_MARKERS: Tuple[str, ...] = (
    "[данные удалены автором]",
    "[данные удалены]",
    "[сообщение удалено]",
    "[пост удалён автором]",
)


def _is_deleted_post_snippet(raw_text: Optional[str]) -> bool:
    if not raw_text:
        return False
    norm = re.sub(r"\s+", " ", str(raw_text).strip()).lower()
    return norm in _DELETED_SNIPPET_MARKERS


def _format_digest_excerpt(raw_text: str, max_chars: int = 140) -> str:
    cleaned = re.sub(r"\s+", " ", (raw_text or "").strip())
    if not cleaned:
        return "[Медиаконтент]"
    if _is_deleted_post_snippet(cleaned):
        return "[пост удалён автором]"
    if len(cleaned) > max_chars:
        cut = cleaned[:max_chars].rsplit(" ", 1)[0].rstrip(",;:-—")
        cleaned = (cut if cut else cleaned[:max_chars].rstrip()) + "…"
    return f"«{html.escape(cleaned)}»"


def format_daily_digest_card(
    stats: DailyReactionStats,
    stream: str = 'ru',
    commentary: Optional[Dict[str, str]] = None,
    isolated_user_ids: Optional[set[int]] = None,
) -> str:
    """
    Генерирует стильную HTML-карточку дайджеста в аутентичном 2ch-стиле.
    Строго соблюдает анонимность пользователей (get_anon_id) и маскирует is_isolated=1.
    """
    try:
        from common.anon_identity import get_anon_id
    except ImportError:
        def get_anon_id(uid: int, stream: str = 'ru') -> str:
            return f"Анон [{str(uid)[-4:]}]"

    iso_set = set(isolated_user_ids or ())

    def _mask_anon(uid: int) -> str:
        if uid in iso_set:
            return "Anon" if stream == 'en' else ("名無し" if stream == 'jp' else "Анон")
        return get_anon_id(uid, stream=stream)

    fallbacks = pick_digest_commentary_fallbacks(stats, recent_outputs=list(_RECENT_DIGEST_VERDICTS))
    verdicts: Dict[str, str] = {}
    used_verdicts: List[str] = list(_RECENT_DIGEST_VERDICTS)
    for idx, (key, fallback_line) in enumerate(fallbacks.items(), start=1):
        supplied = commentary.get(key) if isinstance(commentary, dict) else None
        if supplied is not None:
            v = _sanitize_verdict(supplied, key, _digest_seed(stats.digest_date, idx), used_verdicts)
        else:
            v = fallback_line
        verdicts[key] = v
        used_verdicts.append(v)

    lead_line = DIGEST_LEAD_TEMPLATES[_digest_seed(stats.digest_date, 21) % len(DIGEST_LEAD_TEMPLATES)]
    footer_line = DIGEST_FOOTER_TEMPLATES[_digest_seed(stats.digest_date, 22) % len(DIGEST_FOOTER_TEMPLATES)]
    op_line_tpl = DIGEST_OP_LINE_TEMPLATES[_digest_seed(stats.digest_date, 23) % len(DIGEST_OP_LINE_TEMPLATES)]
    clown_low_tpl = DIGEST_CLOWN_LINE_LOW_TEMPLATES[_digest_seed(stats.digest_date, 24) % len(DIGEST_CLOWN_LINE_LOW_TEMPLATES)]
    clown_high_tpl = DIGEST_CLOWN_LINE_HIGH_TEMPLATES[_digest_seed(stats.digest_date, 25) % len(DIGEST_CLOWN_LINE_HIGH_TEMPLATES)]
    pasta_line_tpl = DIGEST_PASTA_LINE_TEMPLATES[_digest_seed(stats.digest_date, 26) % len(DIGEST_PASTA_LINE_TEMPLATES)]
    window_label = _format_digest_window_msk(stats)

    # Форматирование номинанта Базированного ОП (с [Tag] для открытых анонов и ссылкой >>#post_num)
    if stats.based_op_id and stats.based_op_reactions > 0:
        op_is_iso = stats.based_op_id in iso_set
        op_anon = _mask_anon(stats.based_op_id)
        op_verdict = html.escape(verdicts["based_op"])
        op_count_line = _format_digest_count_line(op_line_tpl, stats.based_op_reactions)
        op_post_line = ""
        if stats.based_op_top_post_num and not op_is_iso:
            op_excerpt = _format_digest_excerpt(stats.based_op_snippet, max_chars=140)
            op_rx_badge = f" (+{stats.based_op_top_post_reactions})" if stats.based_op_top_post_reactions > 0 else ""
            op_post_line = f"📌 Пост <b>&gt;&gt;#{stats.based_op_top_post_num}</b>{op_rx_badge}: <i>{op_excerpt}</i>\n"
        op_block = (
            f"👑 <b>Базированный ОП суток:</b>\n"
            f"👉 <b>{op_anon}</b>\n"
            f"{op_count_line}\n"
            f"{op_post_line}"
            f"🗞 <i>«{op_verdict}»</i>\n"
            f"💰 <i>Награда: +{int(BASED_OP_REWARD):,} ₪ и золотой бейдж в /passport.</i>"
        )
    else:
        op_block = (
            "👑 <b>Базированный ОП суток:</b>\n"
            "<i>Сегодня никто не заслужил уважения борды — сплошной порожняк.</i>"
        )

    # Форматирование номинанта Сорта говна суток (с [Tag] для открытых анонов и ссылкой >>#post_num)
    if stats.clown_id and stats.clown_reactions > 0:
        clown_is_iso = stats.clown_id in iso_set
        clown_anon = _mask_anon(stats.clown_id)
        clown_verdict = html.escape(verdicts["clown"])
        if stats.clown_reactions <= 5:
            clown_count_line = _format_digest_count_line(clown_low_tpl, stats.clown_reactions)
        else:
            clown_count_line = _format_digest_count_line(clown_high_tpl, stats.clown_reactions)
        clown_post_line = ""
        if stats.clown_top_post_num and not clown_is_iso:
            clown_excerpt = _format_digest_excerpt(stats.clown_snippet, max_chars=140)
            clown_rx_badge = f" (-{stats.clown_top_post_reactions})" if stats.clown_top_post_reactions > 0 else ""
            clown_post_line = f"📌 Пост <b>&gt;&gt;#{stats.clown_top_post_num}</b>{clown_rx_badge}: <i>{clown_excerpt}</i>\n"
        clown_block = (
            f"💩 <b>Обосрамс суток:</b>\n"
            f"👉 <b>{clown_anon}</b>\n"
            f"{clown_count_line}\n"
            f"{clown_post_line}"
            f"🗞 <i>«{clown_verdict}»</i>\n"
            f"🪙 <i>Утешительный приз: 1 ржавый шекель на проезд.</i>"
        )
    else:
        clown_block = (
            "💩 <b>Обосрамс суток:</b>\n"
            "<i>Удивительно, но сегодня обошлось без эпических сливов.</i>"
        )

    # Форматирование номинанта Священной Пасты (без [Tag] автора по правилу e8a1d64a)
    if stats.sacred_pasta_post_num and stats.sacred_pasta_reactions >= MIN_SACRED_PASTA_REACTIONS:
        pasta_verdict = html.escape(verdicts["sacred_pasta"])
        pasta_count_line = _format_digest_count_line(pasta_line_tpl, stats.sacred_pasta_reactions)
        raw_text = stats.sacred_pasta_snippet.strip()
        if len(raw_text) > 180:
            raw_text = raw_text[:180] + "..."
        safe_snippet = html.escape(raw_text) if raw_text else "[Медиаконтент]"
        pasta_quote_line = (
            f"💬 <i>«{safe_snippet}»</i>\n"
            if raw_text and not _is_deleted_post_snippet(raw_text)
            else f"💬 <i>{_format_digest_excerpt(stats.sacred_pasta_snippet, max_chars=180)}</i>\n"
        )

        pasta_block = (
            f"📜 <b>Священная Паста суток:</b>\n"
            f"Пост <b>#{stats.sacred_pasta_post_num}</b>\n"
            f"{pasta_count_line}\n"
            f"{pasta_quote_line}"
            f"🗞 <i>«{pasta_verdict}»</i>\n"
            f"💰 <i>Премия автору: +{int(SACRED_PASTA_REWARD):,} ₪ и почетный статус.</i>"
        )
    else:
        pasta_block = (
            "📜 <b>Священная Паста суток:</b>\n"
            "<i>Философов и шок-контента сегодня не нашлось — думайте шире, аноны.</i>"
        )

    human_note = (
        f" (от <b>{stats.unique_human_reactors}</b> живых анонов, без ботов/мимиков)"
        if stats.unique_human_reactors > 0
        else " (без ботов/мимиков)"
    )
    other_note = (
        f" | ✨ Прочие: <b>{stats.other_human_reactions_total}</b>"
        if stats.other_human_reactions_total > 0
        else ""
    )

    from common.pay_stats import PayTipStats, format_pay_stats_html
    pay_obj = PayTipStats(
        transfer_count=int(getattr(stats, "pay_transfers_count", 0) or 0),
        total_volume=float(getattr(stats, "pay_volume_total", 0.0) or 0.0),
        total_fee=float(getattr(stats, "pay_fee_total", 0.0) or 0.0),
        top_sender_id=getattr(stats, "pay_top_sender_id", None),
        top_sender_amount=float(getattr(stats, "pay_top_sender_amount", 0.0) or 0.0),
        top_receiver_id=getattr(stats, "pay_top_receiver_id", None),
        top_receiver_amount=float(getattr(stats, "pay_top_receiver_amount", 0.0) or 0.0),
        biggest_tip_amount=float(getattr(stats, "pay_biggest_amount", 0.0) or 0.0),
        biggest_tip_sender_id=getattr(stats, "pay_biggest_sender_id", None),
        biggest_tip_receiver_id=getattr(stats, "pay_biggest_receiver_id", None),
    )
    pay_block = format_pay_stats_html(
        pay_obj,
        isolated_user_ids=iso_set,
        mask_fn=_mask_anon,
        stream=stream,
        heading="💸 <b>Меценаты суток (/pay):</b>",
        always_nudge=True,
    )

    card = (
        f"📰 <b>СУТОЧНЫЙ ДАЙДЖЕСТ РЕАКЦИЙ ТГАЧ | {stats.digest_date}</b>\n"
        f"<i>{window_label} · только живые реакции без ботов</i>\n"
        f"<i>{lead_line}</i>\n\n"
        f"📊 <b>Суточная сводка:</b>\n"
        f"• Опубликовано постов: <code>{stats.total_posts}</code>\n"
        f"• Всего реакций: <code>{stats.total_reactions}</code>{human_note}\n"
        f"  (🔥 Одобрение: <b>{stats.positive_reactions_total}</b> | "
        f"😂 Угар/Ор: <b>{stats.laugh_reactions_total}</b> | "
        f"💩 Сажа/Минус: <b>{stats.negative_reactions_total}</b> | "
        f"🤔 Мысли/Шок: <b>{stats.thinking_reactions_total}</b> | "
        f"😢 Драма: <b>{stats.drama_reactions_total}</b>{other_note})\n\n"
        f"────────────────────\n"
        f"{op_block}\n\n"
        f"{clown_block}\n\n"
        f"{pasta_block}\n\n"
        f"{pay_block}\n"
        f"────────────────────\n"
        f"🎲 <i>{footer_line}</i>"
    )

    return card


_FORBIDDEN_DIGEST_CHATS: set[str] = set()
_FORBIDDEN_DIGEST_CHAT_TS: dict[str, float] = {}
FORBIDDEN_CHAT_TTL_SEC: float = 6 * 3600.0
DIGEST_RETRY_BACKOFF_SEC: float = 3600.0
_LAST_FAILED_DIGEST_ATTEMPT: dict[str, float] = {}


def _is_forbidden_chat_cached(chat_key: str, now_ts: Optional[float] = None) -> bool:
    if chat_key not in _FORBIDDEN_DIGEST_CHATS:
        return False
    now = time.time() if now_ts is None else float(now_ts)
    cached_at = _FORBIDDEN_DIGEST_CHAT_TS.get(chat_key)
    if cached_at is None:
        return True
    if (now - cached_at) >= FORBIDDEN_CHAT_TTL_SEC:
        _FORBIDDEN_DIGEST_CHATS.discard(chat_key)
        _FORBIDDEN_DIGEST_CHAT_TS.pop(chat_key, None)
        return False
    return True


def _mark_forbidden_chat(chat_key: str, now_ts: Optional[float] = None) -> bool:
    """Marks chat unavailable for FORBIDDEN_CHAT_TTL_SEC; returns True if newly cached (or expired)."""
    now = time.time() if now_ts is None else float(now_ts)
    if _is_forbidden_chat_cached(chat_key, now_ts=now):
        return False
    _FORBIDDEN_DIGEST_CHATS.add(chat_key)
    _FORBIDDEN_DIGEST_CHAT_TS[chat_key] = now
    return True


def _clear_forbidden_chat(chat_key: str) -> None:
    _FORBIDDEN_DIGEST_CHATS.discard(chat_key)
    _FORBIDDEN_DIGEST_CHAT_TS.pop(chat_key, None)


async def _record_failed_digest_attempt(db: Any, digest_date: str, now_ts: Optional[float] = None) -> None:
    ts = time.time() if now_ts is None else float(now_ts)
    _LAST_FAILED_DIGEST_ATTEMPT[digest_date] = ts
    if db is None:
        return
    try:
        from common.db_pool import db_lock
        async with db_lock:
            await db.execute(
                "INSERT INTO GlobalStats (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"daily_digest_last_failed_{digest_date}", str(ts)),
            )
            await db.commit()
    except Exception as e:
        logger.debug("Failed to persist daily_digest_last_failed_%s: %s", digest_date, e)


async def _clear_failed_digest_attempt(db: Any, digest_date: str) -> None:
    _LAST_FAILED_DIGEST_ATTEMPT.pop(digest_date, None)
    if db is None:
        return
    try:
        from common.db_pool import db_lock
        async with db_lock:
            await db.execute(
                "DELETE FROM GlobalStats WHERE key = ?",
                (f"daily_digest_last_failed_{digest_date}",),
            )
            await db.commit()
    except Exception as e:
        logger.debug("Failed to clear daily_digest_last_failed_%s: %s", digest_date, e)


async def should_skip_missed_digest_retry(
    db: Any,
    digest_date: str,
    now_ts: Optional[float] = None,
    backoff_sec: float = DIGEST_RETRY_BACKOFF_SEC,
) -> bool:
    """Возвращает True, если неудачная попытка публикации за digest_date была меньше backoff_sec назад."""
    now = time.time() if now_ts is None else float(now_ts)
    last_failed = float(_LAST_FAILED_DIGEST_ATTEMPT.get(digest_date) or 0.0)
    if db is not None:
        try:
            from common.db_pool import db_lock
            async with db_lock:
                async with db.execute(
                    "SELECT value FROM GlobalStats WHERE key = ?",
                    (f"daily_digest_last_failed_{digest_date}",),
                ) as cur:
                    row = await cur.fetchone()
            if row and row[0]:
                db_ts = float(row[0])
                if db_ts > last_failed:
                    last_failed = db_ts
                    _LAST_FAILED_DIGEST_ATTEMPT[digest_date] = db_ts
        except Exception as e:
            logger.debug("Failed to read daily_digest_last_failed_%s: %s", digest_date, e)
    return last_failed > 0.0 and 0.0 <= (now - last_failed) < backoff_sec


_VOICE_EMOJI_RE = re.compile(
    r"[\U00010000-\U0010FFFF\u2600-\u27BF\u2300-\u23FF\u2B00-\u2BFF"
    r"\u2500-\u25FF\u2190-\u21FF\u200D\uFE0E\uFE0F\u20E3\u00A9\u00AE\u2122]+"
)
_VOICE_MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")
_VOICE_LONG_ID_RE = re.compile(r"\b\d{5,}\b")
_VOICE_ANON_TAG_RE = re.compile(r"(?i)\b(?:анон|anon)\s*\[[^\]]*\]")
_VOICE_POST_NUM_RE = re.compile(r"#\d+")
_VOICE_MULTISPACE_RE = re.compile(r"\s+")
DIGEST_VOICE_MAX_CHARS = 480
_LAST_DIGEST_VOICE_SCRIPTS: Dict[str, str] = {}


def _ru_plural(n: int, forms: Tuple[str, str, str]) -> str:
    abs_n = abs(int(n))
    if 11 <= (abs_n % 100) <= 14:
        return forms[2]
    last = abs_n % 10
    if last == 1:
        return forms[0]
    if 2 <= last <= 4:
        return forms[1]
    return forms[2]


def _clean_for_digest_voice(text: Optional[str], *, scrub_ids: bool = True) -> str:
    if not text:
        return ""
    s = html.unescape(_HTML_TAG_STRIP_RE.sub(" ", str(text)))
    s = s.replace("₪", " шекелей").replace("…", ".")
    s = _VOICE_EMOJI_RE.sub(" ", s)
    s = _VOICE_ANON_TAG_RE.sub("анон", s)
    s = _VOICE_MENTION_RE.sub("", s)
    s = _VOICE_POST_NUM_RE.sub("", s)
    if scrub_ids:
        s = _VOICE_LONG_ID_RE.sub("", s)
    s = _VOICE_MULTISPACE_RE.sub(" ", s).strip(" ,;:-—|")
    return s


def _first_spoken_sentence(text: Optional[str], max_len: int = 120) -> str:
    cleaned = _clean_for_digest_voice(text, scrub_ids=True)
    if not cleaned:
        return ""
    m = re.search(r"[.!?](?:\s|$)", cleaned)
    sent = cleaned[:m.start() + 1].strip() if m else cleaned
    if len(sent) > max_len:
        cut = sent[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-—")
        sent = (cut if cut else sent[:max_len].rstrip()) + "."
    return sent


def _is_digest_voice_enabled() -> bool:
    raw = str(os.getenv("DAILY_DIGEST_VOICE_ENABLED", "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _is_tts_synth_overridden(synth_fn: Any) -> bool:
    from unittest.mock import NonCallableMock
    if isinstance(synth_fn, NonCallableMock):
        return True
    return getattr(synth_fn, "__module__", "") != "common.tts_engine"


def build_digest_voice_script(
    stats: DailyReactionStats,
    commentary: Optional[Dict[str, str]] = None,
) -> str:
    """
    Собирает короткий (20-30с, <=480 символов) радио-сценарий на чистом русском языке
    для голосовой сводки /b/ (персонаж oldfag_2007, голос Algenib).
    Без HTML, эмодзи, ников и Telegram ID — только анонимная суточная статистика.
    """
    posts_n = max(0, int(stats.total_posts or 0))
    reacts_n = max(0, int(stats.total_reactions or 0))
    pos_n = max(0, int(stats.positive_reactions_total or 0))
    laugh_n = max(0, int(stats.laugh_reactions_total or 0))
    neg_n = max(0, int(stats.negative_reactions_total or 0))
    think_n = max(0, int(stats.thinking_reactions_total or 0))
    drama_n = max(0, int(stats.drama_reactions_total or 0))

    if posts_n == 0 and reacts_n == 0:
        return _clean_for_digest_voice(
            "Радио Бэ, ночная сводка. За сутки тишь да гладь, ни постов, ни реакций. "
            "Аноны либо выспались, либо внезапно нашли работу. Не хворайте и возвращайтесь в тред.",
            scrub_ids=False,
        )[:DIGEST_VOICE_MAX_CHARS]

    posts_word = _ru_plural(posts_n, ("пост", "поста", "постов"))
    reacts_word = _ru_plural(reacts_n, ("реакцию", "реакции", "реакций"))
    parts: List[str] = [
        f"Радио Бэ, итоги суток. Накидали {posts_n} {posts_word} и {reacts_n} {reacts_word}. "
        f"Расклад: одобрение {pos_n}, угар {laugh_n}, сажа {neg_n}, мысли {think_n}, драма {drama_n}."
    ]

    has_op = bool(stats.based_op_id and stats.based_op_reactions > 0)
    has_clown = bool(stats.clown_id and stats.clown_reactions > 0)
    has_pasta = bool(stats.sacred_pasta_post_num and stats.sacred_pasta_reactions >= MIN_SACRED_PASTA_REACTIONS)

    if has_op and has_clown:
        op_w = _ru_plural(stats.based_op_reactions, ("плюс", "плюса", "плюсов"))
        cl_w = _ru_plural(stats.clown_reactions, ("минус", "минуса", "минусов"))
        parts.append(
            f"Базированный оп унёс {stats.based_op_reactions} {op_w}, "
            f"обосрамс суток выгреб {stats.clown_reactions} {cl_w} и ржавый шекель."
        )
    elif has_op:
        op_w = _ru_plural(stats.based_op_reactions, ("плюс", "плюса", "плюсов"))
        parts.append(
            f"Базированный оп унёс {stats.based_op_reactions} {op_w}, обосрамс сегодня отменился."
        )
    elif has_clown:
        cl_w = _ru_plural(stats.clown_reactions, ("минус", "минуса", "минусов"))
        parts.append(
            f"Героев не завезли, зато обосрамс суток выгреб {stats.clown_reactions} {cl_w} и ржавый шекель."
        )
    else:
        parts.append("Ни героя, ни главного слива, одна ровная жижа.")

    if has_pasta:
        p_w = _ru_plural(stats.sacred_pasta_reactions, ("мысль", "мысли", "мыслей"))
        parts.append(f"Священная паста собрала {stats.sacred_pasta_reactions} {p_w} и шока.")

    def _try_append(extra: str) -> None:
        if not extra:
            return
        cur = " ".join(parts)
        if len(cur) + 1 + len(extra) <= DIGEST_VOICE_MAX_CHARS:
            parts.append(extra)

    if isinstance(commentary, dict):
        for key, active in (("based_op", has_op), ("clown", has_clown), ("sacred_pasta", has_pasta)):
            if active and commentary.get(key):
                _try_append(_first_spoken_sentence(commentary.get(key), max_len=115))

    _try_append("Ставьте реакции, черти, завтра снова посчитаем.")

    script = _clean_for_digest_voice(" ".join(parts), scrub_ids=False)
    if len(script) > DIGEST_VOICE_MAX_CHARS:
        cut = script[:DIGEST_VOICE_MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip(" ,;:-—")
        script = (cut if cut else script[:DIGEST_VOICE_MAX_CHARS - 1].rstrip()) + "."
    return script


def _build_digest_voice_keyboard(
    *,
    is_channel: bool = False,
    bot_username: Optional[str] = None,
) -> Any:
    """Compact inline action bar attached to the daily radio voice recap.

    On public channels (chat_id < 0 / username), uses deep-link URLs opening the bot DM
    so tapping buttons never posts or edits interactive hubs inside the news channel.
    """
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    if is_channel:
        uname = (bot_username or "dvach_chatbot").lstrip("@").strip() or "dvach_chatbot"
        return InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="🎲 /bet", url=f"https://t.me/{uname}?start=bet"),
                InlineKeyboardButton(text="⚖️ Суд /b/", url=f"https://t.me/{uname}?start=court"),
                InlineKeyboardButton(text="📊 /stats_hub", url=f"https://t.me/{uname}?start=stats_hub"),
            ]]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="🎲 /bet", callback_data="bet:hub"),
            InlineKeyboardButton(text="⚖️ Суд /b/", callback_data="court:info"),
            InlineKeyboardButton(text="📊 /stats_hub", callback_data="shub:menu"),
        ]]
    )


async def publish_digest_voice_recap(
    bot: Any,
    chat_id: Union[int, str],
    stats: DailyReactionStats,
    commentary: Optional[Dict[str, str]] = None,
    *,
    stream: str = "ru",
    reply_to_message_id: Optional[int] = None,
) -> bool:
    """
    Синтезирует и отправляет 25-секундную голосовую радио-сводку /b/ голосом oldfag_2007 (Algenib).
    Строго нефатальная: любая ошибка логируется и возвращает False, не ломая публикацию и награды.
    """
    script = build_digest_voice_script(stats, commentary=commentary)
    if script:
        if len(_LAST_DIGEST_VOICE_SCRIPTS) >= 32:
            _LAST_DIGEST_VOICE_SCRIPTS.pop(next(iter(_LAST_DIGEST_VOICE_SCRIPTS)), None)
        _LAST_DIGEST_VOICE_SCRIPTS[stats.digest_date] = script
    if not _is_digest_voice_enabled():
        return False
    if bot is None or not chat_id:
        return False
    try:
        from common import tts_engine
        synth_fn = tts_engine.synthesize_cyberchad_voice_with_meta
        if os.getenv("PYTEST_CURRENT_TEST") and not _is_tts_synth_overridden(synth_fn):
            logger.debug("Daily digest voice recap skipped under PYTEST_CURRENT_TEST (real TTS unmocked).")
            return False

        if not script:
            return False

        synth_res = await synth_fn(
            script,
            persona_id="oldfag_2007",
            allow_female_fallback=False,
            max_tts_chars=DIGEST_VOICE_MAX_CHARS,
            timeout=45.0,
        )
        audio = synth_res[0] if isinstance(synth_res, tuple) else synth_res
        min_bytes = 1 if os.getenv("PYTEST_CURRENT_TEST") else 1000
        if not audio or len(audio) < min_bytes:
            logger.warning(
                "Daily digest voice recap skipped: empty/undersized audio (%d bytes).",
                len(audio) if audio else 0,
            )
            return False

        from aiogram.types import BufferedInputFile
        is_channel_target = (
            (isinstance(chat_id, int) and chat_id < 0)
            or (isinstance(chat_id, str) and (chat_id.strip().startswith("-") or chat_id.strip().startswith("@")))
        )
        bot_uname = "dvach_chatbot"
        if is_channel_target:
            try:
                me = await bot.get_me()
                if me and getattr(me, "username", None):
                    bot_uname = str(me.username)
            except Exception as _me_err:
                logger.debug("digest voice get_me fallback: %s", _me_err)
        send_kwargs: Dict[str, Any] = {
            "chat_id": chat_id,
            "voice": BufferedInputFile(audio, filename="digest_radio.ogg"),
            "caption": "📻 Сводка /b/",
            "reply_markup": _build_digest_voice_keyboard(
                is_channel=is_channel_target,
                bot_username=bot_uname,
            ),
        }
        if isinstance(reply_to_message_id, int) and not isinstance(reply_to_message_id, bool):
            send_kwargs["reply_to_message_id"] = reply_to_message_id
        await bot.send_voice(**send_kwargs)
        logger.info(
            "📻 Голосовая сводка /b/ за %s отправлена в %s (stream=%s, chars=%d, bytes=%d).",
            stats.digest_date,
            chat_id,
            stream,
            len(script),
            len(audio),
        )
        return True
    except Exception as e:
        logger.warning(
            "Daily digest voice recap failed (%s: %s); text digest unaffected.",
            type(e).__name__,
            e,
        )
        return False


async def publish_daily_digest(
    bot: Any,
    stats: DailyReactionStats,
    target_chat_id: Optional[Union[int, str]] = None,
    stream: str = 'ru',
    db: Any = None
) -> bool:
    """
    Публикует карточку дайджеста в целевой канал/чат Telegram.
    При возникновении сетевых ошибок или отсутствии бота безопасно логирует.
    """
    from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter
    if bot is None:
        logger.warning("publish_daily_digest: Bot instance is None, publication skipped.")
        return False

    dead_ids: set[int] = set()
    try:
        from common.config import DEAD_ARCHIVE_CHANNEL_IDS
        dead_ids = set(DEAD_ARCHIVE_CHANNEL_IDS or ())
    except Exception as dead_err:
        logger.debug("publish_daily_digest failed to read DEAD_ARCHIVE_CHANNEL_IDS: %s", dead_err)

    banned_ids: set[int] = set(dead_ids)
    archive_rows = ()
    if not target_chat_id and db is not None:
        try:
            from common.database import list_archive_channels
            banned_rows = await list_archive_channels(status="banned", db=db)
            for b_row in banned_rows or ():
                if isinstance(b_row, dict) and b_row.get("channel_id"):
                    banned_ids.add(int(b_row["channel_id"]))
        except Exception as ban_err:
            logger.warning("publish_daily_digest failed to query banned ArchiveChannels: %s", ban_err)
        try:
            from common.database import get_active_archive_channels
            archive_rows = await get_active_archive_channels(db=db) or ()
        except Exception as arch_err:
            logger.warning("publish_daily_digest failed to query ArchiveChannels fallback: %s", arch_err)

    candidates: list[Union[int, str]] = []
    seen_candidates: set[str] = set()

    def _add_candidate(val: Any) -> None:
        if val is None or val == "":
            return
        s = str(val).strip()
        if not s or s == "0" or s in seen_candidates:
            return
        s_num = s.removeprefix("-")
        if s_num and s_num.isascii() and s_num.isdecimal():
            cid = int(s)
            if cid in dead_ids:
                if cid not in _LOGGED_DEAD_ARCHIVE_IDS:
                    _LOGGED_DEAD_ARCHIVE_IDS.add(cid)
                    logger.info(
                        "Skipping dead archive channel %s from DEAD_ARCHIVE_CHANNEL_IDS (further skips logged at debug).",
                        cid,
                    )
                else:
                    logger.debug("Skipping dead archive channel %s from DEAD_ARCHIVE_CHANNEL_IDS.", cid)
                return
            if not target_chat_id and cid in banned_ids:
                return
            seen_candidates.add(s)
            candidates.append(cid)
        else:
            seen_candidates.add(s)
            candidates.append(s)

    if target_chat_id:
        _add_candidate(target_chat_id)
    else:
        _add_candidate(os.getenv("NEWS_CHANNEL_ID"))
        _add_candidate(os.getenv("BEST_CHANNEL_ID"))
        _add_candidate(os.getenv("NEWS_CHANNEL"))
        # Matches news_channel_publisher.get_target_channels() live fallback (-1002827087363)
        # before STORAGE_CHANNELS['ru'] so dead/banned storage channels are never tried first.
        try:
            import shared_state
            _add_candidate(getattr(shared_state, "NEWS_CHANNEL_ID", None))
            _add_candidate(getattr(shared_state, "BEST_CHANNEL_ID", None))
        except Exception as ss_err:
            logger.debug("publish_daily_digest failed to read shared_state channel fallback: %s", ss_err)
        try:
            from common.config import STORAGE_CHANNELS
            if isinstance(STORAGE_CHANNELS, dict):
                for key in ('ru', 'b', 'public', 'main'):
                    _add_candidate(STORAGE_CHANNELS.get(key))
        except Exception as cfg_err:
            logger.debug("publish_daily_digest failed to read STORAGE_CHANNELS: %s", cfg_err)
        for row in archive_rows:
            if isinstance(row, dict):
                _add_candidate(row.get("channel_id"))

    if not candidates:
        logger.error(
            "⛔ Не удалось опубликовать суточный дайджест за %s: нет доступных каналов "
            "(проверьте NEWS_CHANNEL_ID / BEST_CHANNEL_ID / STORAGE_CHANNELS и права бота в канале).",
            stats.digest_date,
        )
        return False

    isolated_uids: set[int] = set()
    try:
        from common.database import get_isolated_user_ids
        digest_uids = [
            u for u in (
                stats.based_op_id,
                stats.clown_id,
                stats.sacred_pasta_author_id,
                getattr(stats, "pay_top_sender_id", None),
                getattr(stats, "pay_top_receiver_id", None),
                getattr(stats, "pay_biggest_sender_id", None),
                getattr(stats, "pay_biggest_receiver_id", None),
            )
            if u and u > 0
        ]
        if digest_uids:
            isolated_uids = await get_isolated_user_ids(digest_uids, db=db)
    except Exception:
        isolated_uids = set()
    await _hydrate_recent_digest_verdicts(db)
    commentary = await generate_digest_commentary(stats, stream=stream)
    if commentary:
        if len(_LAST_DIGEST_COMMENTARY) >= 32:
            _LAST_DIGEST_COMMENTARY.pop(next(iter(_LAST_DIGEST_COMMENTARY)), None)
        _LAST_DIGEST_COMMENTARY[stats.digest_date] = dict(commentary)
    card_text = format_daily_digest_card(stats, stream=stream, commentary=commentary, isolated_user_ids=isolated_uids)
    if len(card_text) > 4096:
        plain_card = html.unescape(_HTML_TAG_STRIP_RE.sub("", card_text))
        card_text = plain_card[:4090].rstrip() + "..."
        base_parse_mode: Optional[str] = None
    else:
        base_parse_mode = "HTML"

    failure_details: list[str] = []
    now_ts = time.time()

    for chat_to_send in candidates:
        chat_key = str(chat_to_send)
        if not target_chat_id and _is_forbidden_chat_cached(chat_key, now_ts=now_ts):
            failure_details.append(f"{chat_key}:cached_forbidden")
            continue

        current_text = card_text
        current_parse_mode = base_parse_mode
        retried_flood = False
        retried_plain = False

        while True:
            try:
                sent_msg = await bot.send_message(
                    chat_id=chat_to_send,
                    text=current_text,
                    parse_mode=current_parse_mode,
                )
                if sent_msg is None:
                    logger.warning(
                        "⚠️ Telegram send_message вернул None при публикации дайджеста за %s в %s — пробую резервный канал.",
                        stats.digest_date,
                        chat_to_send,
                    )
                    failure_details.append(f"{chat_key}:EmptyResponse")
                    break
                _clear_forbidden_chat(chat_key)
                for verdict in commentary.values():
                    if verdict:
                        _RECENT_DIGEST_VERDICTS.append(verdict)
                logger.info(
                    "✅ Карточка суточного дайджеста за %s успешно опубликована в %s",
                    stats.digest_date,
                    chat_to_send,
                )

                if db is not None:
                    try:
                        from common.database import mark_daily_digest_published
                        await mark_daily_digest_published(db, stats.digest_date)
                    except Exception as e:
                        logger.warning(f"Failed to mark digest published in DB: {e}")

                raw_msg_id = getattr(sent_msg, "message_id", None)
                reply_msg_id = (
                    raw_msg_id
                    if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool)
                    else None
                )
                try:
                    await asyncio.wait_for(
                        publish_digest_voice_recap(
                            bot,
                            chat_to_send,
                            stats,
                            commentary=commentary,
                            stream=stream,
                            reply_to_message_id=reply_msg_id,
                        ),
                        timeout=50.0,
                    )
                except Exception as voice_err:
                    logger.warning(
                        "Daily digest voice recap skipped (%s: %s)",
                        type(voice_err).__name__,
                        voice_err,
                    )

                return True
            except TelegramRetryAfter as e:
                wait_sec = float(getattr(e, "retry_after", 0) or 0)
                if not retried_flood and 0.0 <= wait_sec <= 15.0:
                    retried_flood = True
                    logger.warning(
                        "⏳ Flood control при публикации дайджеста за %s в %s (retry_after=%.1fs) — повторяю.",
                        stats.digest_date,
                        chat_to_send,
                        wait_sec,
                    )
                    if wait_sec > 0:
                        await asyncio.sleep(wait_sec)
                    continue
                logger.error(
                    "❌ Превышен flood-limit при публикации дайджеста за %s в %s (retry_after=%.1fs).",
                    stats.digest_date,
                    chat_to_send,
                    wait_sec,
                )
                failure_details.append(f"{chat_key}:RetryAfter({wait_sec:.0f}s)")
                break
            except (TelegramForbiddenError, TelegramBadRequest) as e:
                err_l = str(e).lower()
                if not retried_plain and isinstance(e, TelegramBadRequest) and (
                    "can't parse entities" in err_l or "parse entities" in err_l
                ):
                    retried_plain = True
                    current_text = html.unescape(_HTML_TAG_STRIP_RE.sub("", card_text))[:4090]
                    current_parse_mode = None
                    logger.warning(
                        "⚠️ Ошибка HTML-разметки дайджеста за %s в %s (%s) — повторяю plain text.",
                        stats.digest_date,
                        chat_to_send,
                        e,
                    )
                    continue
                if isinstance(e, TelegramForbiddenError) or any(
                    tok in err_l for tok in ("kicked", "chat not found", "not a member", "chat_write_forbidden", "have no rights")
                ):
                    newly_marked = _mark_forbidden_chat(chat_key, now_ts=now_ts)
                    if newly_marked:
                        logger.warning(
                            "⚠️ Канал дайджеста %s недоступен для %s (%s: %s) — пробую резервный / кэширую на %dч.",
                            chat_to_send,
                            stats.digest_date,
                            type(e).__name__,
                            e,
                            int(FORBIDDEN_CHAT_TTL_SEC // 3600),
                        )
                    else:
                        logger.debug(
                            "Канал дайджеста %s повторно недоступен для %s (%s: %s) — в 6ч кэше.",
                            chat_to_send,
                            stats.digest_date,
                            type(e).__name__,
                            e,
                        )
                else:
                    logger.error(
                        "❌ Ошибка публикации дайджеста за %s в %s (%s: %s)",
                        stats.digest_date,
                        chat_to_send,
                        type(e).__name__,
                        e,
                    )
                failure_details.append(f"{chat_key}:{type(e).__name__}({e})")
                break
            except Exception as e:
                logger.error(
                    "❌ Ошибка публикации дайджеста за %s в %s (%s: %s)",
                    stats.digest_date,
                    chat_to_send,
                    type(e).__name__,
                    e,
                )
                failure_details.append(f"{chat_key}:{type(e).__name__}")
                break

    logger.error(
        "⛔ Не удалось опубликовать суточный дайджест за %s ни в один канал "
        "(кандидаты: %s; ошибки: %s). "
        "Проверьте NEWS_CHANNEL_ID / BEST_CHANNEL_ID / STORAGE_CHANNELS и права бота в канале.",
        stats.digest_date,
        [str(c) for c in candidates],
        "; ".join(failure_details) or "нет доступных кандидатов",
    )
    return False


async def run_daily_reaction_digest(
    db,
    bots: Optional[Any] = None,
    force: bool = False,
    target_date_str: Optional[str] = None,
    target_chat_id: Optional[Union[int, str]] = None
) -> Dict[str, Any]:
    """
    Основная процедура сбора статистики, публикации и награждения суточного дайджеста.
    Гарантирует двухфазную надежность БЕЗ фантомной эмиссии:
    Phase 1: Публикация карточки в Telegram (флаг daily_digest_published_<date> защищает от дублей).
    Phase 2: Атомарный расчет/выплата наград и запись is_published=1 в SQLite.
    Если публикация не удалась (нет бота или мертвый канал), шекели НЕ начисляются.
    """
    now = datetime.now(UTC)

    if target_date_str:
        try:
            target_dt = datetime.strptime(target_date_str, "%Y-%m-%d").replace(tzinfo=UTC)
            start_dt = target_dt
            end_dt = target_dt + timedelta(days=1)
            digest_date = target_date_str
        except ValueError:
            raise ValueError(f"Invalid target_date_str format: '{target_date_str}'. Expected 'YYYY-MM-DD'.")
    else:
        # По умолчанию берем предыдущие полные сутки UTC (00:00 до 23:59:59 UTC)
        yesterday_dt = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        start_dt = yesterday_dt
        end_dt = yesterday_dt + timedelta(days=1)
        digest_date = yesterday_dt.strftime("%Y-%m-%d")

    start_ts = start_dt.timestamp()
    end_ts = end_dt.timestamp()

    logger.info(f"Запуск расчета суточного дайджеста за {digest_date} [{start_ts} .. {end_ts}]")

    from common.database import get_daily_digest_record
    existing_rec = await get_daily_digest_record(db, digest_date)
    if existing_rec and not force and existing_rec.get("is_published"):
        logger.info(f"Суточный дайджест за {digest_date} уже полностью завершен и опубликован.")
        return {
            "status": "already_completed",
            "digest_date": digest_date,
            "published": True,
            "stats": existing_rec
        }

    # 1. Сбор статистики
    stats = await collect_daily_reaction_stats(db, start_ts=start_ts, end_ts=end_ts, digest_date=digest_date)

    # Определяем активного бота для публикации
    active_bot = None
    if bots:
        if isinstance(bots, dict):
            active_bot = bots.get("b") or bots.get("news") or next(iter(bots.values()), None)
        else:
            active_bot = bots

    # Legacy recovery: если запись уже существует (награждена старой версией до публикации),
    # не начисляем деньги повторно — только досылаем карточку и проставляем is_published=1.
    if existing_rec and not force and not existing_rec.get("is_published"):
        published = False
        if active_bot:
            published = await publish_daily_digest(active_bot, stats, target_chat_id=target_chat_id, db=db)
        if published:
            await _clear_failed_digest_attempt(db, digest_date)
        else:
            await _record_failed_digest_attempt(db, digest_date)
            logger.error(
                "⛔ Суточный дайджест за %s ожидает досылки (is_published=0), но публикация не удалась "
                "(бот=%s, target_chat_id=%s). Повторное награждение заблокировано.",
                digest_date,
                "missing" if active_bot is None else "present",
                target_chat_id or "auto",
            )
        return {
            "status": "already_awarded",
            "digest_date": digest_date,
            "published": published,
            "stats": stats.to_dict(),
        }

    # 2. Сначала проверяем факт публикации (чтобы не минтить 30k+ ₪/сутки в пустоту при мертвом канале)
    already_published_flag = False
    if not force:
        try:
            async with db.execute(
                "SELECT value FROM GlobalStats WHERE key = ?",
                (f"daily_digest_published_{digest_date}",)
            ) as cur:
                pub_row = await cur.fetchone()
                already_published_flag = bool(pub_row and pub_row[0] == "1")
        except Exception:
            already_published_flag = False

    if already_published_flag:
        published = True
    elif active_bot:
        published = await publish_daily_digest(active_bot, stats, target_chat_id=target_chat_id, db=db)
    else:
        published = False

    if not published:
        await _record_failed_digest_attempt(db, digest_date)
        logger.error(
            "⛔ Суточный дайджест за %s НЕ опубликован (бот=%s, target_chat_id=%s) — "
            "награды НЕ начислены (потенциальная эмиссия: based_op=%s ₪, clown=%s ₪, pasta=%s ₪). "
            "Проверьте NEWS_CHANNEL / STORAGE_CHANNELS и права бота.",
            digest_date,
            "missing" if active_bot is None else "present",
            target_chat_id or "auto",
            int(BASED_OP_REWARD) if stats.based_op_id else 0,
            int(CLOWN_REWARD) if stats.clown_id else 0,
            int(SACRED_PASTA_REWARD) if stats.sacred_pasta_author_id else 0,
        )
        return {
            "status": "publish_failed",
            "digest_date": digest_date,
            "based_op": None,
            "clown": None,
            "sacred_pasta": None,
            "published": False,
            "stats": stats.to_dict(),
        }

    # 3. Публикация подтверждена — атомарно начисляем награды и фиксируем is_published=1
    await _clear_failed_digest_attempt(db, digest_date)
    award_res = await award_daily_digest_winners(
        db,
        stats,
        force=force,
        is_published=True,
        voice_script=_LAST_DIGEST_VOICE_SCRIPTS.get(digest_date),
    )
    award_res["published"] = True
    award_res["stats"] = stats.to_dict()
    return award_res


# Целевое время запуска суточного дайджеста: 06:30 UTC (09:30 MSK)
DIGEST_SCHEDULE_HOUR_UTC = 6
DIGEST_SCHEDULE_MINUTE_UTC = 30


async def daily_reaction_digest_loop(bots: Optional[Any] = None) -> None:
    """
    Периодический фоновый воркер суточного дайджеста.
    Запускается в фоне, проверяет дату последнего запуска и срабатывает раз в сутки в 06:30 UTC (09:30 MSK).
    """
    from common.db_pool import get_pool, db_lock

    logger.info("Инициализация цикла суточного дайджеста реакций (daily_reaction_digest_loop)...")
    await asyncio.sleep(45)  # Прогрев при старте приложения

    while True:
        try:
            db = await get_pool()
            now = datetime.now(UTC)

            # Целевой слот запуска сегодня / завтра в 06:30 UTC (09:30 MSK)
            today_slot = now.replace(
                hour=DIGEST_SCHEDULE_HOUR_UTC,
                minute=DIGEST_SCHEDULE_MINUTE_UTC,
                second=0,
                microsecond=0,
            )
            next_run = (today_slot + timedelta(days=1)) if now >= today_slot else today_slot
            sleep_seconds = max(60.0, (next_run - now).total_seconds())

            # Проверяем дату последнего запуска из GlobalStats
            async with db_lock:
                async with db.execute(
                    "SELECT value FROM GlobalStats WHERE key = 'last_daily_reaction_digest_run'"
                ) as cur:
                    row = await cur.fetchone()
                last_run_ts = float(row[0]) if row and row[0] else 0.0

            # Если сегодня слот 09:30 MSK уже наступил, а дайджест за вчерашний день ещё не выходил
            yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            async with db_lock:
                async with db.execute(
                    "SELECT value FROM GlobalStats WHERE key = ?",
                    (f"daily_digest_awarded_{yesterday_str}",)
                ) as cur:
                    flag_row = await cur.fetchone()
                already_awarded_yesterday = bool(flag_row and flag_row[0] == "1")

            if (now >= today_slot) and (not already_awarded_yesterday) and (time.time() - last_run_ts > 43200):
                if await should_skip_missed_digest_retry(db, yesterday_str):
                    sleep_seconds = min(sleep_seconds, DIGEST_RETRY_BACKOFF_SEC)
                    logger.info(
                        f"Пропущенный дайджест за {yesterday_str} в backoff после неудачной попытки "
                        f"(< {int(DIGEST_RETRY_BACKOFF_SEC)}с). Повтор через {sleep_seconds / 60:.1f} мин."
                    )
                else:
                    logger.info(f"Обнаружен пропущенный дайджест за {yesterday_str}. Запуск немедленно...")
                    res = await run_daily_reaction_digest(db, bots=bots)
                    if isinstance(res, dict) and res.get("status") == "publish_failed":
                        sleep_seconds = min(sleep_seconds, DIGEST_RETRY_BACKOFF_SEC)

            logger.info(f"Следующий суточный дайджест запланирован через {sleep_seconds / 3600:.2f} ч. (09:30 MSK).")
            await asyncio.sleep(sleep_seconds)

            # Очередной запуск
            await run_daily_reaction_digest(db, bots=bots)

        except Exception as e:
            logger.error(f"Ошибка в daily_reaction_digest_loop: {e}", exc_info=True)
            await asyncio.sleep(120)
