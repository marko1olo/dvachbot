# -*- coding: utf-8 -*-
"""
reaction_mimicry_worker.py — Background Worker, Collective Anon Batch LLM, & Jitter Queue

Features:
1. MimicryJitterQueue:
   - Smeared reaction queue ensuring reactions from a 50-post batch are not dumped in 1 second.
   - Adds natural random jitter pauses (30s - 3min, i.e. 30.0 - 180.0 seconds) between consecutive reactions.
   - Background consumer task executes scheduled tasks when due.
   - Supports drain_now() for fast test execution and graceful shutdown.
2. MimicryBatchProcessor:
   - Collects batches of up to 50 recent posts (text + vision tags/descriptions).
   - Calls collective anon LLM prompt (anime, toxic, philosopher, normie).
   - Enqueues classified reactions into MimicryJitterQueue.
   - Atomic state management and persona statistics tracking.
3. apply_mimic_reaction_to_post:
   - Atomic mutation of post reactions in memory and DB.
   - Daily reward/penalty anti-inflation cap.
   - Threshold-based elevation to Best channel.
   - Smooth debounced edit dispatch.
4. reaction_mimicry_worker_loop:
   - Periodic background worker checking post candidate accumulation.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from aiogram import Bot

from shared_state import (
    messages_storage,
    storage_lock,
    pending_edit_tasks,
    pending_edit_lock,
    board_data,
    THREAD_BOARDS,
    LIKES_THRESHOLD,
    POSITIVE_REACTIONS,
    NEGATIVE_REACTIONS,
    CLOWN_REACTION,
    LAUGHING_REACTIONS,
    INSULT_REACTIONS,
)
from common.database import (
    get_pool,
    db_lock,
    get_post_by_num,
    update_post_content,
    deduct_user_global_balance,
    record_user_transaction,
)
from common.db_pool import db_transaction
from reaction_mimicry_engine import (
    load_mimicry_state,
    save_mimicry_state,
    _STATE_FILE_THREAD_LOCK,
    get_or_assign_virtual_reactor,
    get_current_mood,
    compute_batch_reaction_cap,
    is_msk_low_activity_hours,
    evaluate_batch_llm,
    infer_persona_from_reactions,
    evaluate_post_heuristics,
    filter_allowed_mimicry_emojis,
    MAX_PROCESSED_POSTS_HISTORY,
    PERSONAS,
)
from delivery_manager import execute_delayed_edit
from common.task_manager import spawn_task

logger = logging.getLogger("reaction_mimicry")

# Symmetric 24h anti-inflation / anti-griefing limits per author from mimicry
MAX_MIMIC_PAID_REACTIONS_PER_DAY = 2
MAX_MIMIC_PENALTY_PER_DAY = 1
_daily_mimic_author_rewards: Dict[int, List[float]] = {}
_daily_mimic_author_penalties: Dict[int, List[float]] = {}
_daily_mimic_reward_lock = asyncio.Lock()

# Sentinel tags in FileRegistry that do NOT represent real vision descriptions
_JUNK_VISION_TAGS: frozenset[str] = frozenset({
    "error", "download_failed", "safety_rejected", "dead", "no_tags",
    "format_unsupported", "error_no_tags", "error_too_large", "parse_error",
    "unknown", "none", "null", "audio", "sticker_animated",
    "media", "image", "photo", "video", "sticker", "animation", "разное",
})
_NOISE_FILLER_WORDS: frozenset[str] = frozenset({
    "да", "нет", "не", "ага", "угу", "ок", "окей", "пон", "я", "ты", "он",
    "мы", "вы", "i", "yes", "no", "ok", "okay", "k", "lol", "kek", "лол",
    "кек", "ап", "bump", "sage", "бамп", "хз", "xz", "эм", "ну", "мда",
})
_MEDIA_CONTENT_TYPES: frozenset[str] = frozenset({
    "photo", "video", "animation", "sticker", "media_group", "document",
    "audio", "voice", "video_note",
})


def _resolve_mimic_bot(effective_board_id: str | None = None) -> Optional[Bot]:
    """Resolves a live bot via GLOBAL_BOTS or global_bot_pool.get_main_bot()."""
    try:
        from shared_state import GLOBAL_BOTS
        if effective_board_id and isinstance(GLOBAL_BOTS, dict):
            board_bot = GLOBAL_BOTS.get(effective_board_id)
            if board_bot is not None:
                return board_bot
    except Exception:
        pass
    try:
        from common.bot_pool import global_bot_pool
        if global_bot_pool is not None and hasattr(global_bot_pool, "get_main_bot"):
            main_bot = global_bot_pool.get_main_bot()
            if main_bot is not None:
                return main_bot
    except Exception:
        pass
    try:
        from shared_state import GLOBAL_BOTS
        if isinstance(GLOBAL_BOTS, dict):
            return GLOBAL_BOTS.get("b") or next((b for b in GLOBAL_BOTS.values() if b is not None), None)
    except Exception:
        pass
    return None


def _prune_daily_mimic_author_map(
    mapping: Dict[int, List[float]],
    now_ts: float,
    max_entries: int = 2000,
) -> None:
    """Prunes authors whose mimicry timestamps are older than 24h and bounds dict size."""
    expired_uids = [
        uid for uid, ts_list in list(mapping.items())
        if not ts_list or all((now_ts - t) >= 86400.0 for t in ts_list)
    ]
    for uid in expired_uids:
        mapping.pop(uid, None)
    if len(mapping) > max_entries:
        excess = len(mapping) - max_entries
        oldest_uids = sorted(
            mapping.items(),
            key=lambda kv: max(kv[1]) if kv[1] else 0.0,
        )[:excess]
        for uid, _ in oldest_uids:
            mapping.pop(uid, None)


def _prune_daily_mimic_author_rewards(now_ts: float, max_entries: int = 2000) -> None:
    """Prunes authors whose mimicry reward/penalty timestamps are older than 24h."""
    _prune_daily_mimic_author_map(_daily_mimic_author_rewards, now_ts, max_entries=max_entries)
    _prune_daily_mimic_author_map(_daily_mimic_author_penalties, now_ts, max_entries=max_entries)


async def _count_recent_mimic_tx(db: Any, author_id: int, category: str, now_ts: float) -> Optional[int]:
    """Counts persisted mimicry reward/penalty rows in last 24h; returns None on minimal schemas."""
    cutoff_ts = int(now_ts - 86400.0)
    try:
        async with db.execute(
            "SELECT COUNT(*) FROM UserTransactions WHERE user_id = ? AND category = ? AND timestamp >= ?",
            (author_id, category, cutoff_ts),
        ) as cur:
            row = await cur.fetchone()
        if row and isinstance(row[0], int) and not isinstance(row[0], bool):
            return row[0]
    except Exception:
        return None
    return None


def _sample_skewed_pause(min_pause: float, max_pause: float) -> float:
    """Returns a right-skewed lognormal-like delay strictly clamped to [min_pause, max_pause]."""
    if max_pause <= min_pause:
        return min_pause
    u = random.lognormvariate(-0.35, 0.75)
    frac = min(1.0, u / 3.0)
    return min_pause + frac * (max_pause - min_pause)


# =============================================================================
# REACTION APPLICATION TO TELEGRAM POST
# =============================================================================

async def _local_apply_mimic_reaction_to_post(
    post_num: int,
    virtual_user_id: int,
    emojis: Any,
    bot_instance: Optional[Bot] = None,
    board_id: Optional[str] = None
) -> bool:
    """
    Applies a system mimic reaction to a post, saving to DB and dispatching edit:
      1. Adds virtual_user_id reaction to post_data['reactions']['users'].
      2. Syncs post_data['content']['reactions'] and updates database via update_post_content.
      3. Smoothly debounces and edits post copies across Telegram chats via spawn_task(execute_delayed_edit(...)).
      4. Publishes to 'Лучшее' channel if positive reaction threshold is reached.
    """
    if post_num <= 0:
        return False

    clean_emojis = filter_allowed_mimicry_emojis(emojis, max_count=1)
    if not clean_emojis:
        return False

    content_to_save = None
    effective_board_id = board_id or 'b'
    current_positive_count = 0
    human_positive_count = 0
    is_already_best = False

    async with storage_lock:
        post_data = messages_storage.get(post_num)
        if not post_data:
            try:
                db_post = await get_post_by_num(post_num)
                if db_post:
                    content_dict = db_post.get('content') if isinstance(db_post.get('content'), dict) else {}
                    reactions_dict = content_dict.get('reactions', {'users': {}})
                    post_data = {
                        'author_id': db_post.get('author_id'),
                        'timestamp': db_post.get('timestamp'),
                        'content': content_dict,
                        'reactions': reactions_dict,
                        'board_id': db_post.get('board_id', 'b'),
                        'thread_id': db_post.get('thread_id')
                    }
                    messages_storage[post_num] = post_data
            except Exception as db_err:
                logger.debug(f"[apply_mimic_reaction] Could not load post #{post_num} from DB: {db_err}")
                post_data = None

        if not post_data:
            return False

        if _is_excluded_ai_or_system_post(post_data):
            return False

        effective_board_id = board_id or post_data.get('board_id') or 'b'

        if 'reactions' not in post_data or not isinstance(post_data.get('reactions'), dict):
            if isinstance(post_data.get('content'), dict) and 'reactions' in post_data['content']:
                post_data['reactions'] = post_data['content']['reactions']
            else:
                post_data['reactions'] = {'users': {}}

        if 'users' not in post_data['reactions'] or not isinstance(post_data['reactions']['users'], dict):
            post_data['reactions']['users'] = {}

        reactions_storage = post_data['reactions']['users']
        reactions_storage[virtual_user_id] = clean_emojis
        reactions_storage.pop(str(virtual_user_id), None)

        if isinstance(post_data.get('content'), dict):
            post_data['content']['reactions'] = post_data['reactions']

        for r_uid, u_emojis in reactions_storage.items():
            if isinstance(u_emojis, (list, tuple, set)):
                is_virtual = False
                try:
                    is_virtual = 770100001 <= int(r_uid) <= 770199999
                except (ValueError, TypeError):
                    is_virtual = False
                for em in u_emojis:
                    if em in POSITIVE_REACTIONS or em in LAUGHING_REACTIONS:
                        current_positive_count += 1
                        if not is_virtual:
                            human_positive_count += 1

        is_already_best = bool(post_data.get('forwarded_to_best', False))
        if isinstance(post_data.get('content'), dict):
            content_to_save = post_data['content'].copy()

    # 1. Save updated content to DB
    if content_to_save:
        try:
            await update_post_content(post_num, content_to_save)
        except Exception as upd_err:
            logger.warning(f"[apply_mimic_reaction] Failed to update post content for #{post_num}: {upd_err}")

    # 2. Symmetric economy reward / penalty with 24h DB-persisted caps (+2 bonus / -1 penalty)
    author_id = post_data.get('author_id')
    if author_id and author_id > 0:
        is_pos = any(em in POSITIVE_REACTIONS or em in LAUGHING_REACTIONS for em in clean_emojis)
        is_neg = any(em in NEGATIVE_REACTIONS or em in CLOWN_REACTION or em in INSULT_REACTIONS for em in clean_emojis)
        now_ts = time.time()
        async with _daily_mimic_reward_lock:
            _prune_daily_mimic_author_rewards(now_ts)
            cleaned_rewards = [t for t in _daily_mimic_author_rewards.get(author_id, []) if (now_ts - t) < 86400.0]
            cleaned_penalties = [t for t in _daily_mimic_author_penalties.get(author_id, []) if (now_ts - t) < 86400.0]
            if cleaned_rewards:
                _daily_mimic_author_rewards[author_id] = cleaned_rewards
            else:
                _daily_mimic_author_rewards.pop(author_id, None)
            if cleaned_penalties:
                _daily_mimic_author_penalties[author_id] = cleaned_penalties
            else:
                _daily_mimic_author_penalties.pop(author_id, None)

            if is_pos and len(cleaned_rewards) < MAX_MIMIC_PAID_REACTIONS_PER_DAY:
                try:
                    db = await get_pool()
                    db_bonus_count = await _count_recent_mimic_tx(db, author_id, "reaction_mimicry_bonus", now_ts)
                    effective_bonus_count = max(len(cleaned_rewards), db_bonus_count or 0)
                    if effective_bonus_count < MAX_MIMIC_PAID_REACTIONS_PER_DAY:
                        reward_amt = random.randint(150, 300)
                        async with db_transaction(db):
                            await db.execute(
                                """
                                INSERT INTO Users (user_id, board_id, balance, reaction_reward_counter)
                                VALUES (?, ?, ?, 1)
                                ON CONFLICT(user_id, board_id) DO UPDATE SET
                                balance = balance + ?,
                                reaction_reward_counter = COALESCE(reaction_reward_counter, 0) + 1
                                """,
                                (author_id, effective_board_id, reward_amt, reward_amt)
                            )
                            await record_user_transaction(
                                db,
                                author_id,
                                reward_amt,
                                "reaction_mimicry_bonus",
                                f"Реакция анонов на пост #{post_num} ({''.join(clean_emojis)})",
                            )
                        cleaned_rewards.append(now_ts)
                        _daily_mimic_author_rewards[author_id] = cleaned_rewards
                except Exception as econ_err:
                    logger.debug(f"[apply_mimic_reaction] Reward DB error: {econ_err}")
            elif is_neg and len(cleaned_penalties) < MAX_MIMIC_PENALTY_PER_DAY:
                try:
                    db = await get_pool()
                    db_penalty_count = await _count_recent_mimic_tx(db, author_id, "reaction_mimicry_penalty", now_ts)
                    effective_penalty_count = max(len(cleaned_penalties), db_penalty_count or 0)
                    if effective_penalty_count < MAX_MIMIC_PENALTY_PER_DAY:
                        penalty_amt = random.randint(50, 100)
                        deducted = False
                        async with db_transaction(db):
                            async with db.execute(
                                "SELECT balance FROM Users WHERE user_id = ? AND board_id = ?",
                                (author_id, effective_board_id),
                            ) as cur_bal:
                                b_row = await cur_bal.fetchone()
                                cur_b = b_row[0] if b_row and b_row[0] else 0
                            if cur_b > 0:
                                actual_penalty = min(penalty_amt, cur_b)
                                deducted, _ = await deduct_user_global_balance(
                                    db, author_id, effective_board_id, actual_penalty
                                )
                                if deducted:
                                    await record_user_transaction(
                                        db,
                                        author_id,
                                        -actual_penalty,
                                        "reaction_mimicry_penalty",
                                        f"Штраф за реакции на пост #{post_num} ({''.join(clean_emojis)})",
                                    )
                        if deducted:
                            cleaned_penalties.append(now_ts)
                            _daily_mimic_author_penalties[author_id] = cleaned_penalties
                except Exception as econ_err:
                    logger.debug(f"[apply_mimic_reaction] Penalty DB error: {econ_err}")

    # 3. Publish to 'Лучшее' ONLY when real humans drive it (human_positive >= 2)
    best_threshold = 3 if effective_board_id and effective_board_id not in ('b',) else LIKES_THRESHOLD
    if human_positive_count >= 2 and current_positive_count >= best_threshold and not is_already_best:
        resolved_bot = bot_instance
        if not resolved_bot:
            resolved_bot = _resolve_mimic_bot(effective_board_id)
        if resolved_bot:
            try:
                from news_channel_publisher import publish_to_best_channel
                spawn_task(publish_to_best_channel(resolved_bot, effective_board_id, post_num, post_data, current_positive_count))
            except Exception as e:
                logger.warning(f"Error triggering publish_to_best_channel for #{post_num}: {e}")

    # 4. Trigger delayed edit to update reaction keyboard / message display across Telegram
    resolved_bot = bot_instance
    if not resolved_bot:
        resolved_bot = _resolve_mimic_bot(effective_board_id)
    if resolved_bot:
        async with pending_edit_lock:
            if post_num in pending_edit_tasks:
                pending_edit_tasks[post_num].cancel()
            new_task = spawn_task(execute_delayed_edit(post_num, resolved_bot, None, None, delay=3.0))
            pending_edit_tasks[post_num] = new_task

    return True


async def apply_mimic_reaction_to_post(
    post_num: int,
    virtual_user_id: int,
    emojis: Any,
    bot_instance: Optional[Bot] = None,
    board_id: Optional[str] = None
) -> bool:
    """
    Dispatcher for applying mimic reaction: delegates to handlers.message_router if available,
    otherwise uses local implementation.
    """
    try:
        from handlers.message_router import apply_mimic_reaction_to_post as router_apply
        if router_apply is not apply_mimic_reaction_to_post:
            return await router_apply(
                post_num=post_num,
                virtual_user_id=virtual_user_id,
                emojis=emojis,
                bot_instance=bot_instance,
                board_id=board_id
            )
    except (ImportError, AttributeError):
        pass

    return await _local_apply_mimic_reaction_to_post(
        post_num=post_num,
        virtual_user_id=virtual_user_id,
        emojis=emojis,
        bot_instance=bot_instance,
        board_id=board_id
    )


# =============================================================================
# JITTER QUEUE ARCHITECTURE (30s - 3min SMEARING)
# =============================================================================

@dataclass
class MimicryJitterTask:
    post_num: int
    board_id: str
    emojis: List[str]
    persona: str
    virtual_user_id: int
    scheduled_at: float
    created_at: float = field(default_factory=time.time)


class MimicryJitterQueue:
    """
    Queue that smears reactions over time with random jitter pauses (30s - 3min).
    Prevents instantaneous burst-editing of 50 posts and mimics organic human browsing.
    Includes persistent state backup and crash recovery in data/reaction_mimicry_state.json.
    """
    MAX_QUEUE_CAPACITY: int = 200

    def __init__(self):
        self._tasks: List[MimicryJitterTask] = []
        self._lock = asyncio.Lock()
        self._worker_task: Optional[asyncio.Task] = None
        self._load_task: Optional[asyncio.Task] = None
        self._state_loaded: bool = False
        self._stop_event = asyncio.Event()
        self._total_executed = 0

    @property
    def pending_count(self) -> int:
        return len(self._tasks)

    def _tasks_to_dicts(self) -> List[Dict[str, Any]]:
        return [
            {
                "post_num": t.post_num,
                "board_id": t.board_id,
                "emojis": t.emojis,
                "persona": t.persona,
                "virtual_user_id": t.virtual_user_id,
                "scheduled_at": t.scheduled_at,
                "created_at": t.created_at,
            }
            for t in self._tasks
        ]

    async def save_state(self):
        """Persists pending jitter tasks to data/reaction_mimicry_state.json off the event loop."""
        async with self._lock:
            pending_dicts = self._tasks_to_dicts()

        def _persist() -> None:
            with _STATE_FILE_THREAD_LOCK:
                state = load_mimicry_state()
                state["pending_jitter_tasks"] = pending_dicts
                save_mimicry_state(state)

        await asyncio.to_thread(_persist)

    async def load_state(self):
        """Loads pending jitter tasks from data/reaction_mimicry_state.json upon startup/restart."""
        state = await asyncio.to_thread(load_mimicry_state)
        self._state_loaded = True
        pending = state.get("pending_jitter_tasks", [])
        if not pending:
            return

        now = time.time()
        async with self._lock:
            existing_nums = {t.post_num for t in self._tasks}
            for item in pending:
                p_num = item.get("post_num")
                if not p_num or p_num in existing_nums:
                    continue
                sched = float(item.get("scheduled_at", now))
                # If scheduled_at is already in the past during downtime, smoothly space in the near future
                if sched <= now:
                    sched = now + random.uniform(5.0, 30.0)

                task = MimicryJitterTask(
                    post_num=p_num,
                    board_id=item.get("board_id", "b"),
                    emojis=item.get("emojis", ["👍"]),
                    persona=item.get("persona", "based_chad"),
                    virtual_user_id=item.get("virtual_user_id", get_or_assign_virtual_reactor(p_num, item.get("persona", "based_chad"))),
                    scheduled_at=sched,
                    created_at=float(item.get("created_at", now))
                )
                self._tasks.append(task)
                existing_nums.add(p_num)

            if len(self._tasks) > self.MAX_QUEUE_CAPACITY:
                self._tasks = self._tasks[-self.MAX_QUEUE_CAPACITY:]
            self._tasks.sort(key=lambda t: t.scheduled_at)

    async def enqueue(self, task: MimicryJitterTask):
        """Adds a task maintaining sorted order by scheduled_at."""
        async with self._lock:
            self._tasks.append(task)
            if len(self._tasks) > self.MAX_QUEUE_CAPACITY:
                self._tasks = self._tasks[-self.MAX_QUEUE_CAPACITY:]
            self._tasks.sort(key=lambda t: t.scheduled_at)
        await self.save_state()

    async def schedule_batch(
        self,
        batch_reactions: Dict[int, List[str]],
        board_map: Optional[Dict[int, str]] = None,
        min_pause: float = 30.0,
        max_pause: float = 180.0,
        initial_delay: float = 5.0
    ) -> List[MimicryJitterTask]:
        """
        Schedules a batch of reactions across a timeline with randomized jitter pauses.
        
        Args:
            batch_reactions: {post_num: [emoji1, ...]}
            board_map: optional {post_num: board_id}
            min_pause: minimum pause between consecutive reactions (default 30.0s)
            max_pause: maximum pause between consecutive reactions (default 180.0s)
            initial_delay: delay before first reaction (default 5.0s)
        """
        if not batch_reactions:
            return []

        board_map = board_map or {}
        now = time.time()
        current_schedule_cursor = now + initial_delay
        scheduled_tasks: List[MimicryJitterTask] = []

        items = list(batch_reactions.items())
        # Shuffle so reactions across the 50 posts are not in strictly sequential post_num order
        random.shuffle(items)

        async with self._lock:
            for p_num, emojis in items:
                clean_emojis = filter_allowed_mimicry_emojis(emojis, max_count=1)
                if not clean_emojis:
                    continue
                persona = infer_persona_from_reactions(clean_emojis)
                virtual_user_id = get_or_assign_virtual_reactor(p_num, persona)
                b_id = board_map.get(p_num, "b")

                task = MimicryJitterTask(
                    post_num=p_num,
                    board_id=b_id,
                    emojis=clean_emojis,
                    persona=persona,
                    virtual_user_id=virtual_user_id,
                    scheduled_at=current_schedule_cursor
                )
                self._tasks.append(task)
                scheduled_tasks.append(task)

                # Advance cursor with right-skewed lognormal-like jitter pause
                pause = _sample_skewed_pause(min_pause, max_pause)
                current_schedule_cursor += pause

            # Cap queue capacity
            if len(self._tasks) > self.MAX_QUEUE_CAPACITY:
                self._tasks = self._tasks[-self.MAX_QUEUE_CAPACITY:]
            self._tasks.sort(key=lambda t: t.scheduled_at)

        await self.save_state()

        logger.info(
            f"🕒 [MimicryJitterQueue] Scheduled {len(scheduled_tasks)} reactions smeared over "
            f"{(current_schedule_cursor - now):.1f}s ({min_pause:.0f}s-{max_pause:.0f}s jitter)."
        )
        return scheduled_tasks

    async def _consumer_loop(
        self,
        bot_instance: Optional[Bot] = None,
        apply_func: Optional[Callable] = None
    ):
        """Continuously checks the queue and dispatches due tasks."""
        apply_cb = apply_func or apply_mimic_reaction_to_post
        if self._load_task is not None and not self._load_task.done():
            await self._load_task
        elif not self._state_loaded:
            await self.load_state()
        logger.info("🚀 [MimicryJitterQueue] Jitter queue consumer started.")

        try:
            while not self._stop_event.is_set():
                task_to_run: Optional[MimicryJitterTask] = None
                sleep_delay = 1.0

                async with self._lock:
                    now = time.time()
                    if self._tasks:
                        head = self._tasks[0]
                        if head.scheduled_at <= now:
                            task_to_run = self._tasks.pop(0)
                        else:
                            sleep_delay = min(max(0.1, head.scheduled_at - now), 5.0)

                if task_to_run:
                    try:
                        logger.debug(
                            f"⚡ [MimicryJitterQueue] Executing reaction on #{task_to_run.post_num} "
                            f"by {task_to_run.persona} ({task_to_run.emojis})"
                        )
                        await apply_cb(
                            post_num=task_to_run.post_num,
                            virtual_user_id=task_to_run.virtual_user_id,
                            emojis=task_to_run.emojis,
                            bot_instance=bot_instance,
                            board_id=task_to_run.board_id
                        )
                        self._total_executed += 1
                        await self.save_state()
                    except Exception as e:
                        logger.error(f"❌ [MimicryJitterQueue] Error applying reaction for #{task_to_run.post_num}: {e}")
                else:
                    await asyncio.sleep(sleep_delay)
        except asyncio.CancelledError:
            logger.info("🛑 [MimicryJitterQueue] Jitter queue consumer cancelled.")
            raise

    def start(
        self,
        bot_instance: Optional[Bot] = None,
        apply_func: Optional[Callable] = None
    ) -> asyncio.Task:
        """Starts the consumer background task if not already running."""
        if self._worker_task is None or self._worker_task.done():
            self._stop_event.clear()
            if not self._state_loaded and (self._load_task is None or self._load_task.done()):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    self._load_task = spawn_task(self.load_state(), name="mimicry_jitter_load_state")
            self._worker_task = spawn_task(
                self._consumer_loop(bot_instance=bot_instance, apply_func=apply_func),
                name="mimicry_jitter_consumer",
            )
        return self._worker_task

    async def stop(self):
        """Stops the consumer background task gracefully."""
        self._stop_event.set()
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None
        await self.save_state()

    async def drain_now(
        self,
        bot_instance: Optional[Bot] = None,
        apply_func: Optional[Callable] = None
    ) -> int:
        """Immediately executes all pending tasks in the queue (fast-flush)."""
        apply_cb = apply_func or apply_mimic_reaction_to_post
        count = 0
        async with self._lock:
            tasks_to_drain = list(self._tasks)
            self._tasks.clear()

        for t in tasks_to_drain:
            try:
                await apply_cb(
                    post_num=t.post_num,
                    virtual_user_id=t.virtual_user_id,
                    emojis=t.emojis,
                    bot_instance=bot_instance,
                    board_id=t.board_id
                )
                count += 1
                self._total_executed += 1
            except Exception as e:
                logger.error(f"Error draining task #{t.post_num}: {e}")

        await self.save_state()
        return count

    def get_status(self) -> Dict[str, Any]:
        """Returns queue introspection info."""
        now = time.time()
        next_due = (self._tasks[0].scheduled_at - now) if self._tasks else 0.0
        return {
            "pending_count": len(self._tasks),
            "total_executed": self._total_executed,
            "next_due_in_seconds": max(0.0, round(next_due, 1)),
            "is_running": self._worker_task is not None and not self._worker_task.done()
        }


# Global singleton instance
global_jitter_queue = MimicryJitterQueue()


# =============================================================================
# BATCH PROCESSOR ARCHITECTURE (50 POSTS / BATCH)
# =============================================================================

_EXCLUDED_AUTHOR_IDS: frozenset[int] = frozenset({0, 777, 1488148800})
_EXCLUDED_POST_FLAGS: tuple[str, ...] = (
    "is_system",
    "is_system_message",
    "is_ai",
    "is_ai_roast",
    "is_ai_persona",
    "is_ai_generated",
    "is_cyberchad",
    "is_anchor",
    "is_newspaper",
    "is_game",
    "is_bot",
    "is_rate_limit_rejection",
    "rate_limit_rejection",
    "is_forward",
    "is_forwarded",
    "is_digest",
    "is_daily_digest",
    "is_pinned_digest",
)
_EXCLUDED_FORWARD_META_KEYS: tuple[str, ...] = (
    "forward_from",
    "forward_from_chat",
    "forward_origin",
    "forward_date",
)
_EXCLUDED_DIGEST_PREFIXES: tuple[str, ...] = (
    "суточный дайджест реакций",
    "суточный дайджест",
    "дайджест реакций тгач",
    "дайджест реакций",
    "итоги реакции-войн",
)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_LEADING_NON_WORD_RE = re.compile(r"^[\W_]+", re.UNICODE)

try:
    from common.cyberchad_decision import _SELF_HARM_RE as _SHARED_SELF_HARM_RE
except Exception:
    _SHARED_SELF_HARM_RE = None

_SELF_HARM_BAIT_RE = re.compile(
    r"(?i)(?:"
    r"законч\w*\s+(?:свою\s+)?жизн\w*|"
    r"поконч\w*\s+(?:с\s+жизнью|с\s+собой)|"
    r"убей\s+себя|убить\s+себя|"
    r"самоуби[йт]\w*|"
    r"вскройся|повесься|"
    r"выйди\s+в\s+окно|шагн\w*\s+в\s+окно|прыгни\s+с\s+(?:крыш|мост|этаж)"
    r")"
)
_EXCLUDED_PERSONA_KEYS: tuple[str, ...] = (
    "persona_id",
    "persona",
    "roast_text",
    "voice_note_roast_text",
)
_EXCLUDED_AUTHOR_NAMES: tuple[str, ...] = (
    "киберчед",
    "cyberchad",
    "дежурный по 5g",
    "олдфаг-2007",
    "батя-дознаватель",
    "ночной думер",
)
_EXCLUDED_CAPTION_PREFIXES: tuple[str, ...] = (
    "🔥 разъёб от",
    "🔥 разъеб от",
    "📻 сводка дежурного по 5g",
    "📼 ворчание олдфага-2007",
    "🪖 допрос бати-дознавателя",
    "🚬 выдох ночного думера",
    "🧿 благоговение киберчеда",
)


def _is_excluded_ai_or_system_post(post: Optional[Dict[str, Any]]) -> bool:
    """Returns True for ALL AI, bot, anchor, newspaper, game, rate-limit, or system posts."""
    if not isinstance(post, dict):
        return True

    author_id = post.get("author_id")
    if author_id is None:
        author_id = post.get("user_id")
    if author_id is None or isinstance(author_id, bool):
        return True
    if isinstance(author_id, (int, float)):
        if author_id < 0 or int(author_id) in _EXCLUDED_AUTHOR_IDS:
            return True

    raw_content = post.get("content")
    if isinstance(raw_content, dict):
        content_obj: Dict[str, Any] = raw_content
    elif isinstance(raw_content, str):
        try:
            parsed = json.loads(raw_content)
            content_obj = parsed if isinstance(parsed, dict) else {}
        except Exception:
            content_obj = {}
    else:
        content_obj = {}

    for flag in _EXCLUDED_POST_FLAGS:
        if post.get(flag) or content_obj.get(flag):
            return True

    for fwd_key in _EXCLUDED_FORWARD_META_KEYS:
        if post.get(fwd_key) or content_obj.get(fwd_key):
            return True

    post_type = str(post.get("type") or content_obj.get("type") or "").strip().lower()
    if post_type in ("system", "digest", "daily_digest"):
        return True

    for key in _EXCLUDED_PERSONA_KEYS:
        if post.get(key) or content_obj.get(key):
            return True

    for src in (content_obj.get("author"), post.get("author")):
        if isinstance(src, str) and src.strip():
            low_author = src.strip().lower()
            if any(name in low_author for name in _EXCLUDED_AUTHOR_NAMES):
                return True

    caption_val = content_obj.get("caption") or post.get("caption")
    if isinstance(caption_val, str) and caption_val.strip():
        low_cap = caption_val.strip().lower()
        if any(low_cap.startswith(prefix) for prefix in _EXCLUDED_CAPTION_PREFIXES):
            return True

    # Exclude system digest headers and self-harm / suicide-bait posts (#639628, #639859)
    for raw_txt in (
        caption_val,
        content_obj.get("text"),
        content_obj.get("text_content"),
        post.get("text"),
        post.get("text_content"),
    ):
        if not isinstance(raw_txt, str) or not raw_txt.strip():
            continue
        plain_txt = _HTML_TAG_STRIP_RE.sub(" ", raw_txt).replace("ё", "е").replace("Ё", "Е")
        plain_low = re.sub(r"\s+", " ", plain_txt).strip().lower()
        head_low = _LEADING_NON_WORD_RE.sub("", plain_low)
        if any(head_low.startswith(prefix) for prefix in _EXCLUDED_DIGEST_PREFIXES):
            return True
        if _SHARED_SELF_HARM_RE is not None and _SHARED_SELF_HARM_RE.search(plain_low):
            return True
        if _SELF_HARM_BAIT_RE.search(plain_low):
            return True

    return False


def _extract_post_file_ids(post: Dict[str, Any]) -> List[str]:
    """Extracts unique Telegram file_ids from single-media and media_group posts."""
    fids: List[str] = []
    cnt = post.get("content") if isinstance(post.get("content"), dict) else {}
    for src in (post, cnt):
        for key in ("file_id", "media_id"):
            val = src.get(key)
            if isinstance(val, str) and val and val not in fids:
                fids.append(val)
        media_obj = src.get("media")
        if isinstance(media_obj, dict):
            val = media_obj.get("file_id")
            if isinstance(val, str) and val and val not in fids:
                fids.append(val)
        elif isinstance(media_obj, list):
            for item in media_obj:
                if isinstance(item, dict):
                    val = item.get("file_id") or item.get("id")
                    if isinstance(val, str) and val and val not in fids:
                        fids.append(val)
        for list_key in ("files", "media_files"):
            items = src.get(list_key)
            if isinstance(items, (list, tuple, set)):
                for item in items:
                    if isinstance(item, str) and item and item not in fids:
                        fids.append(item)
                    elif isinstance(item, dict):
                        val = item.get("file_id") or item.get("id")
                        if isinstance(val, str) and val and val not in fids:
                            fids.append(val)
    return fids


def _extract_plain_post_text(post: Dict[str, Any]) -> str:
    """Extracts HTML-stripped text/caption from a post dict."""
    cnt = post.get("content") if isinstance(post.get("content"), dict) else {}
    for candidate in (
        post.get("text"),
        post.get("text_content"),
        cnt.get("text"),
        cnt.get("text_content"),
        post.get("caption"),
        cnt.get("caption"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            plain = _HTML_TAG_STRIP_RE.sub(" ", candidate)
            return re.sub(r"\s+", " ", plain).strip()
    return ""


def _extract_valid_vision_tags(post: Dict[str, Any]) -> List[str]:
    """Returns non-placeholder vision tags attached to a post or hydrated from FileRegistry."""
    raw_items: List[Any] = []
    cnt = post.get("content") if isinstance(post.get("content"), dict) else {}
    for src in (post, cnt):
        for key in ("tags", "vision_tags", "media_tags"):
            val = src.get(key)
            if isinstance(val, (list, tuple, set)):
                raw_items.extend(val)
            elif isinstance(val, str) and val.strip():
                raw_items.append(val)
    valid: List[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            continue
        for part in re.split(r"[,;\n\r/]+", item):
            tok = part.strip().lower()
            if tok and len(tok) >= 2 and tok not in _JUNK_VISION_TAGS and tok not in valid:
                valid.append(tok)
    return valid


def _has_valid_description(post: Dict[str, Any]) -> bool:
    cnt = post.get("content") if isinstance(post.get("content"), dict) else {}
    desc = post.get("description") or cnt.get("description")
    if not isinstance(desc, str):
        return False
    clean = re.sub(r"\s+", " ", desc).strip().lower()
    return len(clean) >= 8 and clean not in _JUNK_VISION_TAGS


def _is_noise_or_empty_post(post: Dict[str, Any]) -> bool:
    """
    Returns True for:
      - Media-only posts with empty/noise text AND zero valid vision tags/description.
      - Pure 1-word / punctuation / filler noise posts ('да', 'нет', 'I', 'я', '+', 'ага').
    """
    cnt = post.get("content") if isinstance(post.get("content"), dict) else {}
    plain_text = _extract_plain_post_text(post)
    post_type = str(post.get("type") or cnt.get("type") or "text").strip().lower()
    has_media = post_type in _MEDIA_CONTENT_TYPES or bool(_extract_post_file_ids(post))

    normalized = re.sub(r"[\W_]+", " ", plain_text, flags=re.UNICODE).strip().lower()
    words = normalized.split() if normalized else []
    is_text_meaningful = bool(
        normalized
        and len(normalized) > 2
        and not (len(words) == 1 and words[0] in _NOISE_FILLER_WORDS)
        and any(ch.isalpha() for ch in normalized)
    )

    if has_media:
        if is_text_meaningful:
            return False
        if _extract_valid_vision_tags(post) or _has_valid_description(post):
            return False
        return True

    return not is_text_meaningful


def _extract_reply_to_num(post: Dict[str, Any]) -> Optional[int]:
    cnt = post.get("content") if isinstance(post.get("content"), dict) else {}
    for candidate in (
        post.get("reply_to_post_num"),
        post.get("reply_to_post"),
        cnt.get("reply_to_post"),
        cnt.get("reply_to"),
    ):
        if isinstance(candidate, bool) or candidate is None:
            continue
        try:
            num = int(candidate)
            if num > 0:
                return num
        except (ValueError, TypeError):
            continue
    return None


class MimicryBatchProcessor:
    """
    Orchestrates batch reaction mimicry:
      1. Collects candidates (target 50 posts).
      2. Invokes LLM collective anon analysis (no fragile regexes).
      3. Dispatches results into MimicryJitterQueue with 30s-3min jitter.
      4. Tracks and updates persistent statistics.
    """

    BATCH_SIZE = 50

    @classmethod
    async def collect_candidates(
        cls,
        limit: int = 50,
        board_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Collects eligible candidate posts from memory storage and DB.
        Filters out already reacted posts, ALL AI/bot/system posts, and processed posts.
        """
        state = await asyncio.to_thread(load_mimicry_state)
        processed_set = set(state.get("processed_post_nums", []))
        last_batch_max_post_num = int(state.get("last_batch_max_post_num") or 0)
        now = time.time()

        # Exclude thread-based boards (e.g. /thread/, /test/) from mimicry reactions
        excluded_boards = set(THREAD_BOARDS) | {"thread"}
        if board_id and board_id in excluded_boards:
            return []

        # Collect restricted users (banned, muted, shadowmuted) from RAM and DB
        banned_users_by_board: Dict[str, Set[int]] = {}
        muted_users_by_board: Dict[str, Set[int]] = {}
        for b_key, b_val in board_data.items():
            if not isinstance(b_val, dict):
                continue
            ram_banned = b_val.get("users", {}).get("banned", set())
            if ram_banned:
                banned_users_by_board.setdefault(b_key, set()).update(ram_banned)
            for src_key in ("mutes", "shadow_mutes"):
                src_map = b_val.get(src_key, {})
                if isinstance(src_map, dict):
                    for uid, exp in src_map.items():
                        exp_ts = exp.timestamp() if isinstance(exp, datetime) else (float(exp) if isinstance(exp, (int, float)) else 0.0)
                        if exp_ts > now:
                            muted_users_by_board.setdefault(b_key, set()).add(uid)

        db_conn_for_filters = None
        try:
            db_conn_for_filters = await get_pool()
        except Exception:
            db_conn_for_filters = None

        raw_candidates: List[Dict[str, Any]] = []

        # 1. From messages_storage
        async with storage_lock:
            sorted_items = sorted(messages_storage.items(), key=lambda x: x[0], reverse=True)
            for p_num, p_data in sorted_items[:limit * 2]:
                if isinstance(p_data, dict):
                    p_board = p_data.get("board_id") or "b"
                    if p_board in excluded_boards:
                        continue
                    if board_id and p_board != board_id:
                        continue
                    c = dict(p_data)
                    c["post_num"] = p_num
                    raw_candidates.append(c)

        # 2. From DB if insufficient
        if len(raw_candidates) < limit and db_conn_for_filters is not None:
            try:
                db = db_conn_for_filters
                if board_id:
                    query = (
                        "SELECT post_num, board_id, author_id, content, timestamp, reply_to_post_num "
                        "FROM Posts WHERE board_id = ? AND IFNULL(is_shadow, 0) = 0 ORDER BY post_num DESC LIMIT ?"
                    )
                    params: Tuple[Any, ...] = (board_id, limit * 2)
                else:
                    placeholders = ",".join("?" for _ in excluded_boards)
                    query = (
                        f"SELECT post_num, board_id, author_id, content, timestamp, reply_to_post_num "
                        f"FROM Posts WHERE board_id NOT IN ({placeholders}) AND IFNULL(is_shadow, 0) = 0 ORDER BY post_num DESC LIMIT ?"
                    )
                    params = tuple(sorted(excluded_boards)) + (limit * 2,)
                try:
                    async with db.execute(query, params) as cur:
                        rows = await cur.fetchall()
                except Exception:
                    fallback_query = query.replace(", reply_to_post_num", "")
                    async with db.execute(fallback_query, params) as cur:
                        rows = await cur.fetchall()
                existing_nums = {p.get("post_num") for p in raw_candidates}
                for row in rows:
                    p_num = row[0]
                    if p_num not in existing_nums:
                        cnt = json.loads(row[3]) if isinstance(row[3], str) else (row[3] or {})
                        rx = cnt.get("reactions", {"users": {}})
                        reply_to_num = row[5] if len(row) > 5 else None
                        raw_candidates.append({
                            "post_num": p_num,
                            "board_id": row[1] or "b",
                            "author_id": row[2],
                            "content": cnt,
                            "reactions": rx,
                            "timestamp": row[4],
                            "reply_to_post_num": reply_to_num,
                        })
            except Exception as db_err:
                logger.debug(f"[MimicryBatchProcessor] DB fetch error: {db_err}")

        # Query DB bans and active mutes/shadowmutes for candidate authors
        candidate_author_ids: Set[int] = set()
        for post in raw_candidates:
            a_id = post.get("author_id")
            if isinstance(a_id, int) and a_id > 0:
                candidate_author_ids.add(a_id)

        if candidate_author_ids and db_conn_for_filters is not None:
            author_list = sorted(candidate_author_ids)
            for chunk_start in range(0, len(author_list), 500):
                chunk = author_list[chunk_start:chunk_start + 500]
                placeholders = ",".join("?" for _ in chunk)
                try:
                    async with db_conn_for_filters.execute(
                        f"SELECT user_id, board_id FROM Users WHERE status = 'banned' AND user_id IN ({placeholders})",
                        tuple(chunk),
                    ) as cur:
                        for row in await cur.fetchall():
                            banned_users_by_board.setdefault(row[1] or "b", set()).add(row[0])
                except Exception as ban_err:
                    logger.debug(f"[MimicryBatchProcessor] Ban check DB error: {ban_err}")
                try:
                    async with db_conn_for_filters.execute(
                        f"SELECT user_id, board_id FROM Mutes WHERE expires_at > ? AND user_id IN ({placeholders})",
                        (now,) + tuple(chunk),
                    ) as cur:
                        for row in await cur.fetchall():
                            muted_users_by_board.setdefault(row[1] or "b", set()).add(row[0])
                except Exception as mute_err:
                    logger.debug(f"[MimicryBatchProcessor] Mute check DB error: {mute_err}")

        global_banned_users = banned_users_by_board.get("ALL", set())
        global_muted_users = muted_users_by_board.get("ALL", set())

        # Hydrate FileRegistry vision tags & descriptions for media candidates (chunked <=500)
        file_meta_map: Dict[str, Tuple[str, str]] = {}
        if db_conn_for_filters is not None:
            all_fids: List[str] = []
            seen_fids: Set[str] = set()
            for post in raw_candidates:
                for fid in _extract_post_file_ids(post):
                    if fid not in seen_fids:
                        seen_fids.add(fid)
                        all_fids.append(fid)
            for chunk_start in range(0, len(all_fids), 500):
                chunk = all_fids[chunk_start:chunk_start + 500]
                placeholders = ",".join("?" for _ in chunk)
                try:
                    async with db_conn_for_filters.execute(
                        f"SELECT file_id, tags, description FROM FileRegistry WHERE file_id IN ({placeholders})",
                        tuple(chunk),
                    ) as cur:
                        for row in await cur.fetchall():
                            if row[0]:
                                file_meta_map[row[0]] = (str(row[1] or ""), str(row[2] or ""))
                except Exception as fr_err:
                    logger.debug(f"[MimicryBatchProcessor] FileRegistry hydrate error: {fr_err}")
                    break

        # Filter candidates
        eligible: List[Dict[str, Any]] = []
        for post in raw_candidates:
            p_num = post.get("post_num") or post.get("num")
            if not p_num or p_num <= 0:
                continue

            post_board = post.get("board_id") or "b"
            if post_board in excluded_boards:
                continue

            if post.get("is_shadow") or (isinstance(post.get("content"), dict) and post["content"].get("is_shadow_reject")):
                continue

            if p_num in processed_set or (last_batch_max_post_num > 0 and p_num <= last_batch_max_post_num):
                continue

            author_id = post.get("author_id")
            if isinstance(author_id, int) and author_id > 0:
                if (
                    author_id in global_banned_users
                    or author_id in banned_users_by_board.get(post_board, set())
                    or author_id in global_muted_users
                    or author_id in muted_users_by_board.get(post_board, set())
                ):
                    continue
                try:
                    from common.spam_filter import is_user_in_memory_shadow_muted
                    if is_user_in_memory_shadow_muted(author_id, post_board, now_ts=now):
                        continue
                except Exception:
                    pass

            # Check if virtual anon already reacted
            rx_users = {}
            if isinstance(post.get("reactions"), dict):
                rx_users = post["reactions"].get("users", {})
            elif isinstance(post.get("content"), dict) and isinstance(post["content"].get("reactions"), dict):
                rx_users = post["content"]["reactions"].get("users", {})

            already_reacted_by_anon = False
            if isinstance(rx_users, dict):
                for uid in rx_users.keys():
                    try:
                        if 770100001 <= int(uid) <= 770199999:
                            already_reacted_by_anon = True
                            break
                    except (ValueError, TypeError):
                        pass
            if already_reacted_by_anon:
                continue

            # Check post age: skip if < 10 seconds old
            p_ts = post.get("timestamp")
            if isinstance(p_ts, datetime):
                p_time = p_ts.timestamp()
            elif isinstance(p_ts, (int, float)):
                p_time = float(p_ts)
            else:
                p_time = now

            if (now - p_time) < 10.0:
                continue

            # Exclude ALL AI, bot, anchor, newspaper, game, rate-limit, and system posts
            if _is_excluded_ai_or_system_post(post):
                continue

            # Attach hydrated FileRegistry tags/description before empty-media check
            if file_meta_map:
                hydrated_tags: List[str] = list(post.get("vision_tags") or []) if isinstance(post.get("vision_tags"), list) else (
                    [post["vision_tags"]] if isinstance(post.get("vision_tags"), str) and post["vision_tags"].strip() else []
                )
                hydrated_desc = post.get("description") if isinstance(post.get("description"), str) else ""
                for fid in _extract_post_file_ids(post):
                    meta = file_meta_map.get(fid)
                    if not meta:
                        continue
                    raw_tags, raw_desc = meta
                    if raw_tags.strip():
                        hydrated_tags.append(raw_tags.strip())
                    if not hydrated_desc and raw_desc.strip():
                        hydrated_desc = raw_desc.strip()
                if hydrated_tags:
                    post["vision_tags"] = hydrated_tags
                if hydrated_desc and not post.get("description"):
                    post["description"] = hydrated_desc

            # Skip blind empty-text media with zero valid vision tags & pure 1-word noise
            if _is_noise_or_empty_post(post):
                continue

            eligible.append(post)
            if len(eligible) >= limit:
                break

        # Attach compact parent post snippet (1-2 lines) for reply context
        parent_ids: List[int] = []
        seen_parents: Set[int] = set()
        for post in eligible:
            reply_num = _extract_reply_to_num(post)
            if reply_num:
                post["reply_to_post_num"] = reply_num
                if reply_num not in seen_parents:
                    seen_parents.add(reply_num)
                    parent_ids.append(reply_num)

        parent_snippets: Dict[int, str] = {}
        if parent_ids:
            missing_parent_ids: List[int] = []
            async with storage_lock:
                for p_id in parent_ids:
                    p_obj = messages_storage.get(p_id)
                    if isinstance(p_obj, dict):
                        snip = _extract_plain_post_text(p_obj)
                        if snip:
                            parent_snippets[p_id] = snip[:160]
                        continue
                    missing_parent_ids.append(p_id)
            if missing_parent_ids and db_conn_for_filters is not None:
                for chunk_start in range(0, len(missing_parent_ids), 500):
                    chunk = missing_parent_ids[chunk_start:chunk_start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    try:
                        async with db_conn_for_filters.execute(
                            f"SELECT post_num, content FROM Posts WHERE post_num IN ({placeholders}) AND IFNULL(is_shadow, 0) = 0",
                            tuple(chunk),
                        ) as cur:
                            for row in await cur.fetchall():
                                p_num_val = row[0]
                                p_cnt = json.loads(row[1]) if isinstance(row[1], str) else (row[1] or {})
                                snip = _extract_plain_post_text({"content": p_cnt})
                                if snip:
                                    parent_snippets[p_num_val] = snip[:160]
                    except Exception as parent_err:
                        logger.debug(f"[MimicryBatchProcessor] Parent snippet fetch error: {parent_err}")
                        break

            for post in eligible:
                r_num = post.get("reply_to_post_num")
                if r_num and r_num in parent_snippets:
                    post["reply_to_snippet"] = parent_snippets[r_num]

        return eligible

    @classmethod
    async def process_batch(
        cls,
        candidate_posts: Optional[List[Dict[str, Any]]] = None,
        bot_instance: Optional[Bot] = None,
        use_llm: bool = True,
        jitter_queue: Optional[MimicryJitterQueue] = None,
        min_pause: float = 30.0,
        max_pause: float = 180.0,
        initial_delay: float = 5.0
    ) -> List[Dict[str, Any]]:
        """
        Executes batch reaction mimicry for up to 50 posts:
          1. Collects candidates if not passed.
          2. Evaluates with collective anon LLM cascade.
          3. Schedules reactions into jitter queue (30s - 3min spacing).
          4. Updates persistent state.
        """
        queue = jitter_queue or global_jitter_queue
        posts = candidate_posts if candidate_posts is not None else await cls.collect_candidates(limit=cls.BATCH_SIZE)
        posts = [p for p in posts if not _is_excluded_ai_or_system_post(p)]

        if not posts:
            return []

        # Ensure state is loaded and consumer is running
        if queue._load_task is not None and not queue._load_task.done():
            await queue._load_task
        elif not queue._state_loaded:
            await queue.load_state()
        queue.start(bot_instance=bot_instance)

        # Refresh active mood (fixes stale last_mood_update when worker runs continuously)
        active_mood = await asyncio.to_thread(get_current_mood)

        # Batch evaluation
        if use_llm:
            batch_results = await evaluate_batch_llm(posts, current_mood=active_mood)
        else:
            batch_results = {}
            for p in posts:
                p_num = p.get("post_num") or p.get("num")
                if p_num:
                    _, reactions = evaluate_post_heuristics(p, current_mood=active_mood)
                    cleaned = filter_allowed_mimicry_emojis(reactions, max_count=1)
                    if cleaned:
                        batch_results[p_num] = cleaned

        # Enforce conservative day (2-5) / MSK night (0-2) cap on batches >= 20 posts
        if batch_results and len(posts) >= 20:
            max_allowed = 2 if is_msk_low_activity_hours() else 5
            if len(batch_results) > max_allowed:
                cap = compute_batch_reaction_cap(len(posts))
                if cap == 0:
                    batch_results = {}
                elif len(batch_results) > cap:
                    selected_keys = set(random.sample(list(batch_results.keys()), cap))
                    batch_results = {k: v for k, v in batch_results.items() if k in selected_keys}

        # Map boards for candidates
        board_map: Dict[int, str] = {}
        for p in posts:
            p_num = p.get("post_num") or p.get("num")
            if p_num:
                board_map[p_num] = p.get("board_id") or "b"

        scheduled_tasks: List[MimicryJitterTask] = []
        if batch_results:
            # Schedule batch into jitter queue
            scheduled_tasks = await queue.schedule_batch(
                batch_reactions=batch_results,
                board_map=board_map,
                min_pause=min_pause,
                max_pause=max_pause,
                initial_delay=initial_delay
            )

        # Update persistent state atomically under _STATE_FILE_THREAD_LOCK so concurrent
        # jitter consumer save_state() calls cannot overwrite processed_post_nums.
        scheduled_dicts = []

        def _commit_batch_state() -> None:
            with _STATE_FILE_THREAD_LOCK:
                state = load_mimicry_state()
                proc_list = state.setdefault("processed_post_nums", [])
                proc_set = set(proc_list)
                max_evaluated_num = int(state.get("last_batch_max_post_num") or 0)

                for p in posts:
                    p_num = p.get("post_num") or p.get("num")
                    if p_num and p_num > 0:
                        if p_num not in proc_set:
                            proc_list.append(p_num)
                            proc_set.add(p_num)
                        if p_num > max_evaluated_num:
                            max_evaluated_num = p_num

                if max_evaluated_num > 0:
                    state["last_batch_max_post_num"] = max_evaluated_num

                stats = state.setdefault("persona_stats", {})

                for t in scheduled_tasks:
                    if t.post_num not in proc_set:
                        proc_list.append(t.post_num)
                        proc_set.add(t.post_num)
                    stats[t.persona] = stats.get(t.persona, 0) + len(t.emojis)
                    state["total_reactions_placed"] = state.get("total_reactions_placed", 0) + len(t.emojis)

                    scheduled_dicts.append({
                        "post_num": t.post_num,
                        "board_id": t.board_id,
                        "persona": t.persona,
                        "virtual_user_id": t.virtual_user_id,
                        "emojis": t.emojis,
                        "scheduled_at": t.scheduled_at
                    })

                if len(proc_list) > MAX_PROCESSED_POSTS_HISTORY:
                    state["processed_post_nums"] = proc_list[-MAX_PROCESSED_POSTS_HISTORY:]

                state["last_run_timestamp"] = time.time()
                save_mimicry_state(state)

        await asyncio.to_thread(_commit_batch_state)

        logger.info(f"🎭 [MimicryBatchProcessor] Processed batch of {len(posts)} posts -> {len(scheduled_dicts)} reactions scheduled.")
        return scheduled_dicts


# Backward-compatible wrapper
async def run_reaction_mimicry_cycle(
    candidate_posts: Optional[List[Dict[str, Any]]] = None,
    bot_instance: Optional[Bot] = None
) -> List[Dict[str, Any]]:
    """
    Backward-compatible entry point for running a reaction mimicry cycle.
    In testing/legacy contexts, executes and drains immediately.
    """
    # For immediate return in unit tests, use min_pause=0, max_pause=0, initial_delay=0 and drain
    results = await MimicryBatchProcessor.process_batch(
        candidate_posts=candidate_posts,
        bot_instance=bot_instance,
        min_pause=0.0,
        max_pause=0.0,
        initial_delay=0.0
    )
    # Drain immediately so callers expecting instant effects get them
    await global_jitter_queue.drain_now(bot_instance=bot_instance)
    return results


async def reaction_mimicry_worker_loop(
    bots_provider: Any = None,
    batch_size: int = 50,
    check_interval_sec: float = 60.0
):
    """
    Background worker loop:
      - Periodically monitors post accumulation (target: batch of 50 posts).
      - Runs collective anon LLM analysis.
      - Dispatches reactions into the jitter queue with 30s-180s pauses.
    """
    logger.info("🤖 [reaction_mimicry] Starting collective anon background worker loop...")
    await asyncio.sleep(15.0)

    try:
        while True:
            try:
                bot_instance = None
                if callable(bots_provider):
                    bots = bots_provider()
                    if isinstance(bots, dict):
                        bot_instance = bots.get('b') or bots.get('ru') or (next(iter(bots.values())) if bots else None)
                    elif hasattr(bots, 'send_message'):
                        bot_instance = bots

                # Start queue consumer with resolved bot
                global_jitter_queue.start(bot_instance=bot_instance)

                candidates = await MimicryBatchProcessor.collect_candidates(limit=batch_size)

                # Strictly wait until a full batch (e.g. 50 unseen eligible posts) has accumulated
                should_run_batch = len(candidates) >= batch_size

                if should_run_batch:
                    is_night = is_msk_low_activity_hours()
                    logger.info(
                        f"⚡ [reaction_mimicry] Triggering batch for {len(candidates)} posts "
                        f"(night_mode={is_night})..."
                    )
                    await MimicryBatchProcessor.process_batch(
                        candidate_posts=candidates,
                        bot_instance=bot_instance,
                        min_pause=45.0 if is_night else 30.0,
                        max_pause=300.0 if is_night else 180.0,
                        initial_delay=random.uniform(10.0, 45.0) if is_night else random.uniform(5.0, 20.0)
                    )

            except asyncio.CancelledError:
                logger.info("🛑 [reaction_mimicry] Worker loop cancelled.")
                raise
            except Exception as e:
                logger.error(f"❌ [reaction_mimicry] Error in worker loop: {e}")

            await asyncio.sleep(check_interval_sec)

    except asyncio.CancelledError:
        await global_jitter_queue.stop()
        raise
