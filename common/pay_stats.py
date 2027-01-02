# -*- coding: utf-8 -*-
"""
common/pay_stats.py — Shared SSOT aggregation & privacy-safe rendering for /pay P2P tips.

Used by:
- daily_digest.py (daily news-channel reaction digest)
- stats_generator.py (Sunday weekly chronicle + Chart 29 & Chart 40)
"""
from __future__ import annotations

import hashlib
import html
import math
import re
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Set, Tuple

from common.anon_identity import get_anon_id
from common.cyberchad_coordinator import AI_AUTHOR_IDS, is_mimicry_uid

_FEE_RE = re.compile(r"Налог Абу:\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_VIRTUAL_START = 770100001
_VIRTUAL_END = 770199999
_MSK_TZ = timezone(timedelta(hours=3))
PAY_FEE_WINDOW_HOURS = 6


@dataclass(frozen=True)
class PayFeeQuote:
    base_pct: float
    discount_pct: float
    effective_pct: float
    tier_label: str
    window_label: str
    remaining_str: str
    is_holiday: bool
    total_posts: int
    next_switch_ts: float


def _format_pct(pct: float) -> str:
    if abs(pct - round(pct)) < 1e-6:
        return f"{int(round(pct))}%"
    return f"{pct:.1f}%".replace(".", ",")


def _format_window_remaining(sec: float) -> str:
    rem = max(60, int(round(sec)))
    h = rem // 3600
    m = (rem % 3600) // 60
    if h > 0:
        return f"{h}ч {m}м"
    return f"{m}м"


def get_veteran_fee_discount(total_posts: int) -> Tuple[float, str]:
    """Returns (discount_pct_points, tier_label) based on total non-shadow posts."""
    posts = max(0, int(total_posts or 0))
    if posts >= 1000:
        return 3.0, "Олдфаг"
    if posts >= 250:
        return 2.0, "Ветеран"
    if posts >= 50:
        return 1.0, "Свой"
    return 0.0, "Новичок"


def get_pay_window_rate(now_ts: Optional[float] = None) -> Tuple[float, str, str, bool, float]:
    """
    Deterministic rotating 6-hour MSK transfer fee window:
      - Tax holiday active -> 0% («Налоговые каникулы 🎄»)
      - Otherwise hashed by MSK date + 6h slot:
        20% «Щедрый Абу» (2%), 20% «Скидочное окно» (3%), 45% «Обычный тариф» (5%), 15% «Жадный Абу» (7%)
    Returns (base_pct, window_label, remaining_str, is_holiday, next_switch_ts).
    """
    ts = float(now_ts if now_ts is not None else time.time())
    dt_msk = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_MSK_TZ)
    slot = dt_msk.hour // PAY_FEE_WINDOW_HOURS
    slot_end_hour = (slot + 1) * PAY_FEE_WINDOW_HOURS
    if slot_end_hour >= 24:
        next_dt = (dt_msk + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        next_dt = dt_msk.replace(hour=slot_end_hour, minute=0, second=0, microsecond=0)
    next_ts = next_dt.timestamp()
    rem_str = _format_window_remaining(next_ts - ts)

    try:
        from common.season_config import is_tax_holiday_active
        if is_tax_holiday_active(ts):
            return 0.0, "Налоговые каникулы 🎄", rem_str, True, next_ts
    except Exception:
        pass

    date_key = dt_msk.strftime("%Y-%m-%d")
    digest = hashlib.sha256(f"tgach_pay_fee:{date_key}:{slot}".encode("utf-8")).digest()
    bucket = digest[0] % 100
    if bucket < 20:
        return 2.0, "Щедрый Абу 🔥", rem_str, False, next_ts
    if bucket < 40:
        return 3.0, "Скидочное окно ✨", rem_str, False, next_ts
    if bucket < 85:
        return 5.0, "Обычный тариф", rem_str, False, next_ts
    return 7.0, "Жадный Абу 💸", rem_str, False, next_ts


def get_pay_fee_quote(total_posts: int = 0, now_ts: Optional[float] = None) -> PayFeeQuote:
    """Computes effective /pay transfer fee combining the current 6h MSK window and veteran post discount."""
    posts = max(0, int(total_posts or 0))
    base_pct, window_label, rem_str, is_holiday, next_ts = get_pay_window_rate(now_ts=now_ts)
    discount_pct, tier_label = get_veteran_fee_discount(posts)
    if is_holiday or base_pct <= 0.0:
        eff_pct = 0.0
        eff_disc = 0.0
    else:
        min_floor = 0.5 if posts >= 1000 else 1.0
        eff_pct = max(min_floor, round(base_pct - discount_pct, 2))
        eff_disc = max(0.0, round(base_pct - eff_pct, 2))
    return PayFeeQuote(
        base_pct=base_pct,
        discount_pct=eff_disc,
        effective_pct=eff_pct,
        tier_label=tier_label,
        window_label=window_label,
        remaining_str=rem_str,
        is_holiday=is_holiday,
        total_posts=posts,
        next_switch_ts=next_ts,
    )


def compute_pay_fee(amount: float, fee_pct: float) -> float:
    """Calculates fee in shekels for a transfer amount and percentage rate."""
    if not isinstance(amount, (int, float)) or isinstance(amount, bool):
        return 0.0
    if math.isnan(amount) or math.isinf(amount) or amount <= 0:
        return 0.0
    pct = max(0.0, float(fee_pct or 0.0))
    if pct <= 0.0:
        return 0.0
    return round(float(amount) * (pct / 100.0), 2)


async def get_user_total_posts_safe(db: Any, user_id: int) -> int:
    """Fetches summed posts_count across boards for veteran fee discounts; returns 0 on mock/error."""
    if db is None or not user_id or user_id <= 0 or not hasattr(db, "execute"):
        return 0
    try:
        async with db.execute(
            "SELECT COALESCE(SUM(posts_count), 0) FROM Users WHERE user_id = ?",
            (int(user_id),),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return 0
        val = row[0]
        if isinstance(val, (int, float)) and not isinstance(val, bool) and not math.isnan(val):
            return max(0, int(val))
    except Exception:
        return 0
    return 0


def format_pay_fee_summary(quote: PayFeeQuote) -> str:
    """Concise Russian HTML label explaining current window rate and veteran discount."""
    eff_s = _format_pct(quote.effective_pct)
    base_s = _format_pct(quote.base_pct)
    if quote.is_holiday:
        return f"<b>0%</b> ({quote.window_label})"
    if quote.discount_pct > 0:
        disc_s = _format_pct(quote.discount_pct)
        return (
            f"<b>{eff_s}</b> (тариф «{quote.window_label}» {base_s}, "
            f"скидка {quote.tier_label} −{disc_s}, смена через {quote.remaining_str})"
        )
    return f"<b>{eff_s}</b> («{quote.window_label}», смена через {quote.remaining_str})"


@dataclass
class PayTipStats:
    transfer_count: int = 0
    total_volume: float = 0.0
    total_fee: float = 0.0
    unique_senders: int = 0
    unique_receivers: int = 0
    top_sender_id: Optional[int] = None
    top_sender_amount: float = 0.0
    top_sender_count: int = 0
    top_receiver_id: Optional[int] = None
    top_receiver_amount: float = 0.0
    top_receiver_count: int = 0
    biggest_tip_amount: float = 0.0
    biggest_tip_sender_id: Optional[int] = None
    biggest_tip_receiver_id: Optional[int] = None
    top_pair_sender_id: Optional[int] = None
    top_pair_receiver_id: Optional[int] = None
    top_pair_amount: float = 0.0
    top_pair_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def referenced_user_ids(self) -> list[int]:
        uids: list[int] = []
        for u in (
            self.top_sender_id,
            self.top_receiver_id,
            self.biggest_tip_sender_id,
            self.biggest_tip_receiver_id,
            self.top_pair_sender_id,
            self.top_pair_receiver_id,
        ):
            if isinstance(u, int) and u > 0 and u not in uids:
                uids.append(u)
        return uids


def _is_excluded_uid(uid: int, extra_excluded: Set[int]) -> bool:
    if uid <= 0:
        return True
    if uid in extra_excluded or uid in AI_AUTHOR_IDS:
        return True
    if _VIRTUAL_START <= uid <= _VIRTUAL_END:
        return True
    try:
        if is_mimicry_uid(uid):
            return True
    except Exception:
        pass
    return False


def _unpack_row(row: Any) -> Tuple[int, int, float, str, float]:
    """Extracts (row_id, user_id, amount, description, timestamp) from tuple or dict."""
    if isinstance(row, Mapping):
        return (
            int(row.get("id") or 0),
            int(row.get("user_id") or 0),
            float(row.get("amount") or 0.0),
            str(row.get("description") or ""),
            float(row.get("timestamp") or 0.0),
        )
    return (
        int(row[0] or 0),
        int(row[1] or 0),
        float(row[2] or 0.0),
        str(row[3] or ""),
        float(row[4] or 0.0),
    )


def _parse_fee(description: str) -> float:
    m = _FEE_RE.search(description or "")
    if not m:
        return 0.0
    try:
        val = float(m.group(1))
        return val if val >= 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def aggregate_pay_rows(
    rows: Sequence[Any],
    *,
    exclude_user_ids: Optional[Iterable[int]] = None,
) -> PayTipStats:
    """
    Pure aggregator over UserTransactions rows where category = 'pay'.
    Pairs outgoing sender rows (amount < 0) with incoming receiver rows (amount > 0)
    by matching timestamp (within 2s) and net transfer amount, preventing double counting
    and excluding self-transfers, virtual mimicry IDs, and AI IDs.
    """
    stats = PayTipStats()
    if not rows:
        return stats

    extra_excl = {int(u) for u in (exclude_user_ids or ()) if u}
    outgoing: list[Tuple[int, int, float, float, float]] = []  # (id, uid, abs_amt, fee, ts)
    incoming: list[Tuple[int, int, float, float]] = []  # (id, uid, amt, ts)
    excluded_out_keys: list[Tuple[float, float, float]] = []  # (ts, abs_amt, net_est)

    for raw in rows:
        try:
            rid, uid, amt, desc, ts = _unpack_row(raw)
        except (IndexError, TypeError, ValueError):
            continue
        if amt == 0.0:
            continue
        if _is_excluded_uid(uid, extra_excl):
            if amt < 0:
                abs_a = abs(amt)
                fee_a = min(abs_a, _parse_fee(desc))
                excluded_out_keys.append((ts, abs_a, max(0.0, abs_a - fee_a)))
            continue
        if amt < 0:
            abs_amt = abs(amt)
            fee = min(abs_amt, _parse_fee(desc))
            outgoing.append((rid, uid, abs_amt, fee, ts))
        else:
            incoming.append((rid, uid, amt, ts))

    used_in: set[int] = set()
    sender_sum: dict[int, float] = defaultdict(float)
    sender_cnt: dict[int, int] = defaultdict(int)
    recv_sum: dict[int, float] = defaultdict(float)
    recv_cnt: dict[int, int] = defaultdict(int)
    pair_sum: dict[Tuple[int, int], float] = defaultdict(float)
    pair_cnt: dict[Tuple[int, int], int] = defaultdict(int)

    for _out_id, s_uid, abs_amt, parsed_fee, s_ts in sorted(outgoing, key=lambda x: (x[4], x[0])):
        net_est = max(0.0, abs_amt - parsed_fee)
        match_idx: Optional[int] = None
        best_diff = 999999.0

        for idx, (_in_id, r_uid, r_amt, r_ts) in enumerate(incoming):
            if idx in used_in:
                continue
            if abs(r_ts - s_ts) > 2.0:
                continue
            # Outgoing row is -(net + fee), so r_amt <= abs_amt + 0.05
            if r_amt > abs_amt + 0.05:
                continue
            diff = abs(r_amt - net_est)
            if diff <= 1.5 and diff < best_diff:
                best_diff = diff
                match_idx = idx
            elif parsed_fee == 0.0 and abs_amt >= r_amt and r_amt > 0 and match_idx is None:
                # Legacy rows without "(Налог Абу: ...)" description
                if abs_amt <= r_amt * 1.15 + 1.0:
                    match_idx = idx
                    best_diff = diff

        if match_idx is not None:
            used_in.add(match_idx)
            _, r_uid, r_amt, _r_ts = incoming[match_idx]
            if r_uid == s_uid:
                continue  # Ignore self-transfer
            net_amt = r_amt
            eff_fee = max(0.0, abs_amt - r_amt) if parsed_fee == 0.0 else parsed_fee
            stats.transfer_count += 1
            stats.total_volume += net_amt
            stats.total_fee += eff_fee
            sender_sum[s_uid] += net_amt
            sender_cnt[s_uid] += 1
            recv_sum[r_uid] += net_amt
            recv_cnt[r_uid] += 1
            pair_sum[(s_uid, r_uid)] += net_amt
            pair_cnt[(s_uid, r_uid)] += 1
            if net_amt > stats.biggest_tip_amount:
                stats.biggest_tip_amount = net_amt
                stats.biggest_tip_sender_id = s_uid
                stats.biggest_tip_receiver_id = r_uid
        else:
            # Outgoing row without matched receiver in window
            if net_est <= 0:
                continue
            stats.transfer_count += 1
            stats.total_volume += net_est
            stats.total_fee += parsed_fee
            sender_sum[s_uid] += net_est
            sender_cnt[s_uid] += 1
            if net_est > stats.biggest_tip_amount:
                stats.biggest_tip_amount = net_est
                stats.biggest_tip_sender_id = s_uid
                stats.biggest_tip_receiver_id = None

    # Record unmatched incoming rows only if receiver side is completely orphaned
    # (and not the paired credit of an excluded synthetic/AI sender row).
    for idx, (_in_id, r_uid, r_amt, r_ts) in enumerate(incoming):
        if idx in used_in or r_amt <= 0:
            continue
        matched_excl = None
        for e_idx, (e_ts, e_abs, e_net) in enumerate(excluded_out_keys):
            if abs(r_ts - e_ts) <= 2.0 and r_amt <= e_abs + 0.05 and abs(r_amt - e_net) <= 1.5:
                matched_excl = e_idx
                break
        if matched_excl is not None:
            excluded_out_keys.pop(matched_excl)
            continue
        stats.transfer_count += 1
        stats.total_volume += r_amt
        recv_sum[r_uid] += r_amt
        recv_cnt[r_uid] += 1
        if r_amt > stats.biggest_tip_amount:
            stats.biggest_tip_amount = r_amt
            stats.biggest_tip_sender_id = None
            stats.biggest_tip_receiver_id = r_uid

    stats.total_volume = round(stats.total_volume, 2)
    stats.total_fee = round(stats.total_fee, 2)
    stats.unique_senders = len(sender_sum)
    stats.unique_receivers = len(recv_sum)

    if sender_sum:
        top_s_uid, top_s_amt = max(sender_sum.items(), key=lambda kv: (kv[1], sender_cnt[kv[0]], -kv[0]))
        stats.top_sender_id = top_s_uid
        stats.top_sender_amount = round(top_s_amt, 2)
        stats.top_sender_count = sender_cnt[top_s_uid]

    if recv_sum:
        top_r_uid, top_r_amt = max(recv_sum.items(), key=lambda kv: (kv[1], recv_cnt[kv[0]], -kv[0]))
        stats.top_receiver_id = top_r_uid
        stats.top_receiver_amount = round(top_r_amt, 2)
        stats.top_receiver_count = recv_cnt[top_r_uid]

    if pair_sum:
        (ps, pr), p_amt = max(pair_sum.items(), key=lambda kv: (kv[1], pair_cnt[kv[0]], -kv[0][0]))
        stats.top_pair_sender_id = ps
        stats.top_pair_receiver_id = pr
        stats.top_pair_amount = round(p_amt, 2)
        stats.top_pair_count = pair_cnt[(ps, pr)]

    return stats


def collect_pay_tip_stats_sync(
    cursor: Any,
    start_ts: float,
    end_ts: float,
    *,
    exclude_user_ids: Optional[Iterable[int]] = None,
) -> PayTipStats:
    """Synchronous collector for stats_generator.py (sqlite3.Cursor)."""
    try:
        cursor.execute(
            """SELECT id, user_id, amount, description, timestamp
               FROM UserTransactions
               WHERE category = 'pay' AND timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC, id ASC""",
            (float(start_ts), float(end_ts)),
        )
        rows = cursor.fetchall() or []
    except Exception:
        return PayTipStats()
    return aggregate_pay_rows(rows, exclude_user_ids=exclude_user_ids)


async def collect_pay_tip_stats_async(
    db: Any,
    start_ts: float,
    end_ts: float,
    *,
    exclude_user_ids: Optional[Iterable[int]] = None,
) -> PayTipStats:
    """Asynchronous collector for daily_digest.py (aiosqlite Connection)."""
    if db is None:
        return PayTipStats()
    try:
        async with db.execute(
            """SELECT id, user_id, amount, description, timestamp
               FROM UserTransactions
               WHERE category = 'pay' AND timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC, id ASC""",
            (float(start_ts), float(end_ts)),
        ) as cur:
            rows = await cur.fetchall()
    except Exception:
        return PayTipStats()
    return aggregate_pay_rows(rows or [], exclude_user_ids=exclude_user_ids)


def _fmt_shekels_plain(val: float) -> str:
    n = int(round(val))
    return f"{n:,}".replace(",", " ") + " ₪"


def _mask_user_label(
    uid: Optional[int],
    iso_set: Set[int],
    mask_fn: Optional[Callable[[int], str]],
    stream: str = "ru",
) -> str:
    if not uid or uid <= 0 or uid in iso_set:
        return "Анон"
    if callable(mask_fn):
        raw = str(mask_fn(uid) or "").strip()
        return html.escape(raw) if raw else "Анон"
    return html.escape(f"Анон [{get_anon_id(uid, stream)}]")


def format_pay_stats_html(
    stats: PayTipStats,
    *,
    isolated_user_ids: Optional[Iterable[int]] = None,
    mask_fn: Optional[Callable[[int], str]] = None,
    stream: str = "ru",
    heading: str = "💸 <b>Меценаты суток (/pay):</b>",
    always_nudge: bool = False,
) -> str:
    """
    Renders a concise, privacy-safe HTML block summarizing P2P /pay tips.
    Never exposes [Tag] of isolated users or raw Telegram numeric IDs.
    """
    if stats.transfer_count <= 0 or stats.total_volume <= 0:
        if always_nudge:
            return (
                f"{heading}\n"
                "<i>Пока тихо — понравился пост? Кинь автору монетку реплаем: <code>/pay 500</code>!</i>"
            )
        return ""

    iso_set = {int(u) for u in (isolated_user_ids or ()) if u}
    fee_part = (
        f" · в Фонд Абу: <b>{_fmt_shekels_plain(stats.total_fee)}</b>"
        if stats.total_fee > 0
        else ""
    )
    lines = [
        heading,
        f"Переводов: <b>{stats.transfer_count}</b> на сумму <b>{_fmt_shekels_plain(stats.total_volume)}</b>{fee_part}",
    ]
    if stats.top_sender_id and stats.top_sender_amount > 0:
        s_lbl = _mask_user_label(stats.top_sender_id, iso_set, mask_fn, stream=stream)
        lines.append(f"• Щедрейший донатер: <b>{s_lbl}</b> (<b>{_fmt_shekels_plain(stats.top_sender_amount)}</b>)")
    if stats.top_receiver_id and stats.top_receiver_amount > 0:
        r_lbl = _mask_user_label(stats.top_receiver_id, iso_set, mask_fn, stream=stream)
        lines.append(f"• Топ по чаевым: <b>{r_lbl}</b> (<b>{_fmt_shekels_plain(stats.top_receiver_amount)}</b>)")
    if stats.biggest_tip_amount > 0 and stats.biggest_tip_sender_id and stats.biggest_tip_receiver_id:
        bs = _mask_user_label(stats.biggest_tip_sender_id, iso_set, mask_fn, stream=stream)
        br = _mask_user_label(stats.biggest_tip_receiver_id, iso_set, mask_fn, stream=stream)
        lines.append(f"• Рекордный перевод: {bs} → {br} (<b>{_fmt_shekels_plain(stats.biggest_tip_amount)}</b>)")
    lines.append("<i>Кинуть монетку автору реплаем: <code>/pay 500</code> (тариф плавает 2–7%, ветеранам скидка, в каникулы 0%).</i>")
    return "\n".join(lines)
