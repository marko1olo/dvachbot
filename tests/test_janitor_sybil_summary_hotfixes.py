# -*- coding: utf-8 -*-
"""Hotfix regressions (Dec 2026):
- Janitor ticket is shop-only, capped, globally synced (no MAX-merge refund).
- Forwarded messages don't trigger Sybil duplicate mutes; replies quoting
  another user aren't instant Sybil hits.
- Summaries: Gemini output cap raised, truncated (<1200 chars @ finish=length)
  outputs rejected, Telegraph pages don't get placeholder-only single nodes.
- work_shifts counter self-heals from unlocked work achievements.
"""
import asyncio
import json
import time

import pytest

LONG_TEXT = (
    "Это длинный текст пасты которую кто-то отправил на борду и она "
    "достаточно длинная чтобы пройти порог проверки на сибилов и стены текста. "
    "Продолжаем набирать символы чтобы нормализованная длина была больше семидесяти знаков точно."
)


# ---------------- Janitor merge / grant ----------------

def test_merge_clamps_bloated_janitor_counter():
    from common.bot_helpers import merge_user_active_items_rows, JANITOR_MAX_DELETES_LEFT
    future = int(time.time()) + 3600
    rows = [
        ("b", json.dumps({"janitor_until": future, "janitor_deletes_left": 39})),
        ("sex", json.dumps({"janitor_until": future, "janitor_deletes_left": 34})),
    ]
    merged = merge_user_active_items_rows(rows, board_id="b", user_id=1)
    assert merged["janitor_deletes_left"] == JANITOR_MAX_DELETES_LEFT


def test_merge_expired_janitor_ticket_has_zero_deletes():
    from common.bot_helpers import merge_user_active_items_rows
    past = int(time.time()) - 10
    rows = [("b", json.dumps({"janitor_until": past, "janitor_deletes_left": 30}))]
    merged = merge_user_active_items_rows(rows, board_id="b", user_id=1)
    assert merged.get("janitor_until") == past
    assert merged.get("janitor_deletes_left") == 0


def test_merge_janitor_history_is_global_union():
    from common.bot_helpers import merge_user_active_items_rows
    now = int(time.time())
    rows = [
        ("b", json.dumps({"janitor_del_history": [now - 100], "last_janitor_del_ts": now - 100})),
        ("sex", json.dumps({"janitor_del_history": [now - 50], "last_janitor_del_ts": now - 50})),
    ]
    merged = merge_user_active_items_rows(rows, board_id="b", user_id=1)
    assert merged["janitor_del_history"] == [now - 100, now - 50]
    assert merged["last_janitor_del_ts"] == now - 50


def test_grant_janitor_ticket_caps_and_expired_carryover():
    from common.bot_helpers import grant_janitor_ticket, JANITOR_MAX_DELETES_LEFT
    now = int(time.time())
    items = {"janitor_until": now - 100, "janitor_deletes_left": 30}
    grant_janitor_ticket(items, now=now)
    assert items["janitor_deletes_left"] == 3  # expired leftovers don't carry
    assert items["janitor_until"] == now + 6 * 3600

    items2 = {"janitor_until": now + 3600, "janitor_deletes_left": 5}
    grant_janitor_ticket(items2, now=now)
    assert items2["janitor_deletes_left"] == JANITOR_MAX_DELETES_LEFT
    assert items2["janitor_until"] == now + 3600 + 6 * 3600


def test_work_shifts_floor_from_achievements():
    from common.bot_helpers import merge_user_active_items_rows
    rows = [
        ("b", json.dumps({"work_shifts": 2, "unlocked_achievements": ["ach_first_work", "ach_work_1000"]})),
        ("sex", json.dumps({})),
    ]
    merged = merge_user_active_items_rows(rows, board_id="b", user_id=1)
    assert merged["work_shifts"] == 1000


def test_work_vacancies_no_free_janitor_drops():
    from common.work_engine import WORK_VACANCIES
    for job_id in ("sweeper", "mod_b"):
        assert WORK_VACANCIES[job_id].get("item_drop") != "janitor_broom", job_id


def test_lootbox_janitor_payload_scrapped_not_granted():
    import lootbox_engine
    now = int(time.time())
    items, final_cash, _note = lootbox_engine.apply_lootbox_reward(
        {}, {"janitor_until": now + 6 * 3600, "janitor_deletes_left": 5}, 0, case_type="trash"
    )
    assert not items.get("janitor_until")
    assert not items.get("janitor_deletes_left")
    assert final_cash >= 200


# ---------------- Sybil / forward / reply ----------------

@pytest.fixture(autouse=True)
def _reset_wall_tracker():
    from common import spam_filter
    spam_filter._board_recent_wall_of_texts.clear()
    yield
    spam_filter._board_recent_wall_of_texts.clear()


def test_sybil_forward_exempt_and_not_recorded():
    from common.spam_filter import check_sybil_and_wall_of_text_raid
    now = time.time()
    hit, _reason, _sec = check_sybil_and_wall_of_text_raid(111, "b", LONG_TEXT, now_ts=now)
    assert not hit  # first sighting records
    # Different user forwards the same text -> exempt, and NOT recorded
    hit, _r, sec = check_sybil_and_wall_of_text_raid(222, "b", LONG_TEXT, now_ts=now + 10, is_forward=True)
    assert not hit and sec == 0
    # Third user posting it as-is still hits the ORIGINAL record only once
    hit, reason, sec = check_sybil_and_wall_of_text_raid(333, "b", LONG_TEXT, now_ts=now + 20)
    assert hit and "Sybil Raid" in reason and sec == 86400


def test_sybil_reply_quoting_other_user_exempt():
    from common.spam_filter import check_sybil_and_wall_of_text_raid
    now = time.time()
    check_sybil_and_wall_of_text_raid(111, "b", LONG_TEXT, now_ts=now)
    hit, _r, _s = check_sybil_and_wall_of_text_raid(222, "b", LONG_TEXT, now_ts=now + 10, is_reply=True)
    assert not hit


def test_sybil_blocked_copycat_never_hijacks_original_author():
    from common.spam_filter import check_sybil_and_wall_of_text_raid
    now = time.time()
    # 1. Original author A posts long text
    hit_a1, _, _ = check_sybil_and_wall_of_text_raid(111, "b", LONG_TEXT, now_ts=now)
    assert not hit_a1
    # 2. Copycat B posts identical text -> blocked by Sybil Raid, must NOT pollute tracker
    hit_b, reason_b, sec_b = check_sybil_and_wall_of_text_raid(222, "b", LONG_TEXT, now_ts=now + 18)
    assert hit_b and "111" in reason_b and sec_b == 86400
    # 3. Original author A posts again 3m later -> must NOT be falsely blamed for copying blocked B
    hit_a2, reason_a2, _ = check_sybil_and_wall_of_text_raid(111, "b", LONG_TEXT, now_ts=now + 220)
    assert not hit_a2, f"Original author framed by blocked copycat: {reason_a2}"


def test_sybil_quote_reply_does_not_steal_ownership_or_block_double_tap():
    from common.spam_filter import check_sybil_and_wall_of_text_raid
    now = time.time()
    # 1. Author A posts long text
    assert not check_sybil_and_wall_of_text_raid(111, "b", LONG_TEXT, now_ts=now)[0]
    # 2. User B quote-replies (exempt)
    assert not check_sybil_and_wall_of_text_raid(222, "b", LONG_TEXT, now_ts=now + 1.0, is_reply=True)[0]
    # 3. Author A double-taps within 3.0s -> must still be double_tap_drop (not shadowed by B)
    hit_dt, reason_dt, sec_dt = check_sybil_and_wall_of_text_raid(111, "b", LONG_TEXT, now_ts=now + 2.0)
    assert hit_dt and reason_dt == "double_tap_drop" and sec_dt == 0
    # 4. Author A posts again 100s later -> must NOT trigger Sybil Raid blaming B
    hit_a, reason_a, _ = check_sybil_and_wall_of_text_raid(111, "b", LONG_TEXT, now_ts=now + 100.0)
    assert not hit_a, f"Quote-replier stole ownership: {reason_a}"


# ---------------- Telegraph truncation ----------------

class _FakeResp:
    status_code = 200

    def __init__(self, payload_json):
        self._j = payload_json
        self.text = json.dumps(payload_json)

    def raise_for_status(self):
        return None

    def json(self):
        return self._j


def test_telegraph_single_huge_node_keeps_head(monkeypatch):
    import summarize as sz

    captured = {}

    def fake_post(url, data=None, timeout=None, proxies=None):
        captured["data"] = data
        return _FakeResp({"ok": True, "result": {"url": "https://telegra.ph/test"}})

    import requests as _requests
    monkeypatch.setattr(_requests, "post", fake_post)

    node = {"tag": "p", "children": [{"tag": "b", "children": ["HEADMARKER"]}, "y" * 70000]}
    url = sz._telegraph_create_page_sync("tok", "Title", [node])
    assert url == "https://telegra.ph/test"
    content = captured["data"]["content"]
    assert "HEADMARKER" in content
    assert "Текст сокращен из-за лимита Telegraph" in content
    assert len(content.encode("utf-8")) < 60000


def test_telegraph_pretruncate_threshold_raised(monkeypatch):
    import summarize as sz

    captured = {}

    def fake_create(token, title, nodes):
        captured["nodes"] = nodes
        return "https://telegra.ph/big"

    monkeypatch.setattr(sz, "get_telegraph_token", lambda: "token")
    monkeypatch.setattr(sz, "_telegraph_create_page_sync", fake_create)
    body = ("Слово " * 4200)  # ~25k chars > old 18000 cap, < new 32000
    url = sz._create_telegraph_page_blocking("T", body)
    assert url == "https://telegra.ph/big"

    def _texts(node):
        out = []
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, dict):
            for c in node.get("children") or []:
                out.extend(_texts(c))
        return out

    total = sum(len(t) for n in captured["nodes"] for t in _texts(n))
    assert total > 20000


# ---------------- Gemini cap ----------------

def test_gemini_native_max_output_tokens_raised():
    import summarize as sz

    seen = {}

    class _Resp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}]}

    class _Client:
        async def post(self, url, json=None, timeout=None):
            seen["payload"] = json
            return _Resp()

    async def _run():
        return await sz._call_gemini_native_rest(_Client(), "gemini-3.5-flash", "key", "sys", "user")

    text, finish = asyncio.run(_run())
    assert text == "ok"
    assert seen["payload"]["generationConfig"]["maxOutputTokens"] >= 8192


# ---------------- Loader timeout ----------------

def test_get_user_active_items_timeout_raises_not_empty(monkeypatch):
    import common.bot_helpers as bh

    monkeypatch.setattr(bh, "_ACTIVE_ITEMS_FETCH_TIMEOUT", 0.05)
    monkeypatch.setattr(bh, "_ACTIVE_ITEMS_FETCH_ATTEMPTS", 2)

    class _SlowCtx:
        async def __aenter__(self):
            await asyncio.sleep(1.0)
            return self

        async def __aexit__(self, *a):
            return False

        async def fetchall(self):
            return []

    class _SlowDB:
        def execute(self, *a, **k):
            return _SlowCtx()

    async def _run():
        return await bh._get_user_active_items(_SlowDB(), 424242, "b")

    with pytest.raises(RuntimeError):
        asyncio.run(_run())
