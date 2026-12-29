import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import delivery_manager
import shared_state
from delivery_manager import (
    DELIVERY_MAX_CONSECUTIVE_PRIORITY,
    MessageDeliveryTask,
    _get_next_scheduled_item,
    _scheduler_consecutive_priority,
    cumulative_post_metrics,
    message_queues,
    message_worker,
    purge_deleted_post_from_delivery_queues,
)
from shared_state import (
    BoundedDict,
    board_data,
    posts_pending_deletion,
    weekly_active_users,
)


def _make_item(
    post_num: int,
    *,
    phase: str = "full",
    recipients: set[int] | None = None,
    enqueued_at: float = 100.0,
    board_id: str = "b",
    thread_id: str | None = None,
    text: str | None = None,
) -> dict:
    return {
        "post_num": post_num,
        "board_id": board_id,
        "delivery_phase": phase,
        "recipients": set(recipients) if recipients is not None else {1, 2},
        "content": {"type": "text", "text": text or f"post {post_num}"},
        "enqueued_at": enqueued_at,
        "thread_id": thread_id,
    }


def _fake_delivery_results(recipients, *, stats=None, remaining=None, interrupted_reason=None):
    res = MagicMock()
    sent_count = len(recipients)
    res.__len__.return_value = sent_count
    res.remaining_recipients = set(remaining or ())
    res.interrupted_reason = interrupted_reason
    res.stats = stats if stats is not None else {"success": sent_count}
    return res


@pytest.fixture(autouse=True)
def reset_ordering_state():
    board_id = "b"
    old_queue = message_queues.get(board_id)
    old_board = board_data.get(board_id)
    old_weekly = weekly_active_users.get(board_id)
    old_drain = shared_state.drain_shutdown_requested
    old_shutdown = shared_state.is_shutting_down

    message_queues[board_id] = asyncio.Queue()
    _scheduler_consecutive_priority.clear()
    posts_pending_deletion.clear()
    cumulative_post_metrics.clear()
    shared_state.drain_shutdown_requested = False
    shared_state.is_shutting_down = False
    weekly_active_users[board_id] = {1}
    board_data[board_id] = {
        "users": {"banned": set(), "active": set(range(1, 500))},
        "user_settings": {},
        "user_state": {uid: {"location": "main"} for uid in range(1, 500)},
    }

    yield

    if old_queue is not None:
        message_queues[board_id] = old_queue
    if old_board is not None:
        board_data[board_id] = old_board
    if old_weekly is not None:
        weekly_active_users[board_id] = old_weekly
    shared_state.drain_shutdown_requested = old_drain
    shared_state.is_shutting_down = old_shutdown
    _scheduler_consecutive_priority.clear()
    posts_pending_deletion.clear()
    cumulative_post_metrics.clear()


@pytest.mark.asyncio
async def test_priority_lane_orders_strictly_ascending_by_post_num():
    queue = message_queues["b"]
    # Enqueue newer post first (634877) then older post (634858).
    await queue.put(_make_item(634877, phase="full", enqueued_at=100.0))
    await queue.put(_make_item(634858, phase="full", enqueued_at=200.0))
    await queue.put(_make_item(634865, phase="priority", enqueued_at=150.0))

    order = []
    while not queue.empty():
        item, bypass = await _get_next_scheduled_item("b", queue)
        assert bypass is False
        order.append((item["post_num"], item["delivery_phase"]))
        queue.task_done()

    assert order == [
        (634858, "full"),
        (634865, "priority"),
        (634877, "full"),
    ]
    await queue.join()


@pytest.mark.asyncio
async def test_passive_lane_orders_strictly_ascending_by_post_num():
    queue = message_queues["b"]
    await queue.put(_make_item(634877, phase="passive", enqueued_at=50.0))
    await queue.put(_make_item(634870, phase="passive_slice", enqueued_at=60.0))
    await queue.put(_make_item(634858, phase="passive", enqueued_at=200.0))

    order = []
    while not queue.empty():
        item, bypass = await _get_next_scheduled_item("b", queue)
        assert bypass is False
        order.append((item["post_num"], item["delivery_phase"]))
        queue.task_done()

    assert order == [
        (634858, "passive"),
        (634870, "passive_slice"),
        (634877, "passive"),
    ]
    await queue.join()


@pytest.mark.asyncio
async def test_priority_beats_passive_when_both_exist():
    queue = message_queues["b"]
    await queue.put(_make_item(634858, phase="passive", enqueued_at=10.0))
    await queue.put(_make_item(634850, phase="passive_slice", enqueued_at=20.0))
    await queue.put(_make_item(634877, phase="full", enqueued_at=100.0))

    order = []
    while not queue.empty():
        item, _ = await _get_next_scheduled_item("b", queue)
        order.append((item["post_num"], item["delivery_phase"]))
        queue.task_done()

    assert order == [
        (634877, "full"),
        (634850, "passive_slice"),
        (634858, "passive"),
    ]


@pytest.mark.asyncio
async def test_requeued_passive_slice_does_not_get_overtaken_by_newer_passive():
    """
    Reproduces the #634858 vs #634877 failure:
    - #634858 splits into priority + large passive tail.
    - While #634858 sends priority, #634877 arrives as full.
    - #634877 priority runs before #634858 passive, leaving both passive tails in queue.
    - #634858's passive slices MUST drain completely before #634877's passive slices.
    """
    queue = message_queues["b"]
    # 1 active user (1) + 45 passive users (100..144) >= PRIORITY_SPLIT_MIN_PASSIVE (30)
    recipients_58 = {1} | set(range(100, 145))
    recipients_77 = {1} | set(range(200, 245))
    await queue.put(_make_item(634858, phase="full", recipients=recipients_58, enqueued_at=10.0))

    dispatched: list[tuple[int, str]] = []
    worker_task = None

    async def fake_send(cfg):
        pnum = cfg.content["post_num"]
        dispatched.append((pnum, cfg.delivery_phase))
        # While #634858 sends its priority phase, newer post #634877 arrives.
        if pnum == 634858 and cfg.delivery_phase == "priority":
            await queue.put(_make_item(634877, phase="full", recipients=recipients_77, enqueued_at=20.0))
        return _fake_delivery_results(cfg.recipients)

    with (
        patch("delivery_manager.send_message_to_users", side_effect=fake_send),
        patch("delivery_manager._persist_durable_delivery_item", new=AsyncMock(return_value=None)),
        patch("delivery_manager._delete_durable_delivery_item", new=AsyncMock(return_value=None)),
        patch("delivery_manager._passive_slice_size_for_content", return_value=20),
        patch("archive_manager._forward_post_to_realtime_archive", new=AsyncMock(return_value=None)),
    ):
        worker_task = asyncio.create_task(message_worker("Worker-b", "b", MagicMock()))
        await asyncio.wait_for(queue.join(), timeout=5.0)
        worker_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker_task

    assert dispatched[:2] == [(634858, "priority"), (634877, "priority")]
    passive_order = [pnum for pnum, phase in dispatched[2:] if phase in ("passive", "passive_slice")]
    assert passive_order == [634858, 634858, 634858, 634877, 634877, 634877]


@pytest.mark.asyncio
async def test_transient_retry_preserves_passive_order():
    """A transient failure on older passive #634858 requeues it without letting #634877 overtake."""
    queue = message_queues["b"]
    await queue.put(_make_item(634858, phase="passive", recipients={10}, enqueued_at=10.0))
    await queue.put(_make_item(634877, phase="passive", recipients={11}, enqueued_at=20.0))

    attempts = []

    async def fake_send(cfg):
        pnum = cfg.content["post_num"]
        attempts.append(pnum)
        if pnum == 634858 and attempts.count(634858) == 1:
            raise RuntimeError("transient network blip")
        return _fake_delivery_results(cfg.recipients)

    with (
        patch("delivery_manager.send_message_to_users", side_effect=fake_send),
        patch("delivery_manager._persist_durable_delivery_item", new=AsyncMock(return_value=None)),
        patch("delivery_manager.asyncio.sleep", new=AsyncMock(return_value=None)),
        patch("archive_manager._forward_post_to_realtime_archive", new=AsyncMock(return_value=None)),
    ):
        worker_task = asyncio.create_task(message_worker("Worker-b", "b", MagicMock()))
        await asyncio.wait_for(queue.join(), timeout=5.0)
        worker_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker_task

    assert attempts == [634858, 634858, 634877]


@pytest.mark.asyncio
async def test_anti_starvation_drains_oldest_passive_after_n_priority_dispatches():
    queue = message_queues["b"]
    await queue.put(_make_item(634858, phase="passive", recipients={10}, enqueued_at=1.0))
    next_pnum = 634877
    await queue.put(_make_item(next_pnum, phase="full", recipients={1}, enqueued_at=2.0))
    next_pnum += 1

    dispatched: list[tuple[int, str]] = []

    async def fake_send(cfg):
        nonlocal next_pnum
        pnum = cfg.content["post_num"]
        dispatched.append((pnum, cfg.delivery_phase))
        # Continuously keep a newer full post in the queue.
        if len(dispatched) < DELIVERY_MAX_CONSECUTIVE_PRIORITY + 3:
            await queue.put(_make_item(next_pnum, phase="full", recipients={1}, enqueued_at=float(next_pnum)))
            next_pnum += 1
        return _fake_delivery_results(cfg.recipients)

    with (
        patch("delivery_manager.send_message_to_users", side_effect=fake_send),
        patch("delivery_manager._persist_durable_delivery_item", new=AsyncMock(return_value=None)),
        patch("archive_manager._forward_post_to_realtime_archive", new=AsyncMock(return_value=None)),
    ):
        worker_task = asyncio.create_task(message_worker("Worker-b", "b", MagicMock()))
        await asyncio.wait_for(queue.join(), timeout=5.0)
        worker_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker_task

    assert dispatched[:DELIVERY_MAX_CONSECUTIVE_PRIORITY] == [
        (634877 + i, "full") for i in range(DELIVERY_MAX_CONSECUTIVE_PRIORITY)
    ]
    # Anti-starvation tick MUST run #634858 passive even though full posts remain queued
    # and passive_preemptions is still 0.
    assert dispatched[DELIVERY_MAX_CONSECUTIVE_PRIORITY] == (634858, "passive")
    assert _scheduler_consecutive_priority["b"] == 0


@pytest.mark.asyncio
async def test_consecutive_priority_resets_when_no_passive_waiting():
    queue = message_queues["b"]
    for i in range(DELIVERY_MAX_CONSECUTIVE_PRIORITY + 2):
        await queue.put(_make_item(634800 + i, phase="full"))

    while not queue.empty():
        await _get_next_scheduled_item("b", queue)
        queue.task_done()

    assert _scheduler_consecutive_priority["b"] == 0

    # Because no passive items waited during the burst above, the next full item
    # still beats a newly arrived passive item immediately.
    await queue.put(_make_item(634858, phase="passive"))
    await queue.put(_make_item(634890, phase="full"))
    first, bypass = await _get_next_scheduled_item("b", queue)
    assert first["post_num"] == 634890
    assert bypass is False
    queue.task_done()


@pytest.mark.asyncio
async def test_deleted_priority_does_not_burn_anti_starvation_or_survive_purge():
    queue = message_queues["b"]
    await queue.put(_make_item(634858, phase="passive", enqueued_at=10.0))
    await queue.put(_make_item(634860, phase="full", enqueued_at=11.0))
    await queue.put(_make_item(634861, phase="full", enqueued_at=12.0))
    posts_pending_deletion.add(634860)

    item, _ = await _get_next_scheduled_item("b", queue)
    assert item["post_num"] == 634860
    assert _scheduler_consecutive_priority.get("b", 0) == 0
    queue.task_done()

    # Add another slice for 634858 and purge 634858 completely.
    await queue.put(_make_item(634858, phase="passive_slice", enqueued_at=15.0))
    removed = purge_deleted_post_from_delivery_queues(634858, "b")
    assert removed == 2
    assert queue.qsize() == 1
    remaining, _ = await _get_next_scheduled_item("b", queue)
    assert remaining["post_num"] == 634861
    queue.task_done()


@pytest.mark.asyncio
async def test_same_post_num_tie_breaks_by_enqueued_at_then_fifo():
    queue = message_queues["b"]
    await queue.put(_make_item(634858, phase="full", enqueued_at=30.0, text="late"))
    await queue.put(_make_item(634858, phase="full", enqueued_at=10.0, text="early-1"))
    await queue.put(_make_item(634858, phase="full", enqueued_at=10.0, text="early-2"))

    texts = []
    while not queue.empty():
        item, _ = await _get_next_scheduled_item("b", queue)
        texts.append(item["content"]["text"])
        queue.task_done()

    assert texts == ["early-1", "early-2", "late"]


@pytest.mark.asyncio
async def test_drain_shutdown_sees_full_queue_size_and_drains_ordered():
    queue = message_queues["b"]
    shared_state.drain_shutdown_requested = True
    await queue.put(_make_item(634877, phase="passive", recipients={10}))
    await queue.put(_make_item(634858, phase="passive", recipients={11}))
    await queue.put(_make_item(634890, phase="full", recipients={1}))

    assert queue.qsize() == 3

    dispatched = []

    async def fake_send(cfg):
        dispatched.append((cfg.content["post_num"], cfg.delivery_phase))
        return _fake_delivery_results(cfg.recipients)

    with (
        patch("delivery_manager.send_message_to_users", side_effect=fake_send),
        patch("delivery_manager._persist_durable_delivery_item", new=AsyncMock(return_value=None)),
        patch("archive_manager._forward_post_to_realtime_archive", new=AsyncMock(return_value=None)),
    ):
        worker_task = asyncio.create_task(message_worker("Worker-b", "b", MagicMock()))
        await asyncio.wait_for(queue.join(), timeout=5.0)
        worker_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker_task

    assert dispatched == [(634890, "full"), (634858, "passive"), (634877, "passive")]
    assert queue.qsize() == 0


def test_scheduler_state_is_strictly_bounded():
    assert isinstance(_scheduler_consecutive_priority, BoundedDict)
    assert _scheduler_consecutive_priority.max_size == 256
    for i in range(400):
        _scheduler_consecutive_priority[f"board_{i}"] = 1
    assert len(_scheduler_consecutive_priority) <= 256


@pytest.mark.asyncio
async def test_direct_task_bypass_preemption_flag_only_skips_once():
    queue = message_queues["b"]
    await queue.put(_make_item(634877, phase="full", recipients={1}))
    msg_data = _make_item(634858, phase="passive", recipients={10})
    msg_data["passive_preemptions"] = 0

    task = MessageDeliveryTask("Worker-b", "b", MagicMock(), queue, msg_data)
    task._bypass_preemption = True
    assert await task._handle_preemption() is False
    assert msg_data["passive_preemptions"] == 0
    # Flag is single-shot: subsequent call resumes normal preemption.
    assert await task._handle_preemption() is True
    assert msg_data["passive_preemptions"] == 1
