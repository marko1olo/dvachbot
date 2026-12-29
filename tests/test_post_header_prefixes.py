import random
import re
from unittest.mock import patch
import pytest

from post_helpers import _get_random_header_prefix, format_header


def test_get_random_header_prefix_aryan():
    """Verify that 'Ариец - ', 'Кобилджон - ', 'Брентон Таррант - ', 'Херобрин - ' prefixes are returned and empty string for >= 0.188."""
    test_cases = [
        (0.167, "Свиноёб - "),
        (0.168, "Ариец - "),
        (0.169, "Ариец - "),
        (0.16999, "Ариец - "),
        (0.171, "Кобилджон - "),
        (0.177, "Брентон Таррант - "),
        (0.183, "Херобрин - "),
        (0.188, ""),
        (0.250, ""),
        (0.800, ""),
    ]

    for rand_val, expected in test_cases:
        with patch("random.random", return_value=rand_val):
            actual = _get_random_header_prefix(lang='ru')
            assert actual == expected, f"At {rand_val}: expected '{expected}', got '{actual}'"


def test_get_random_header_prefix_distribution_monte_carlo():
    """Verify calibrated probability is ~18.8% (up to 0.188) and all prefixes drop under Monte Carlo."""
    rng = random.Random(42)
    trials = 20000
    counts = {}

    with patch("random.random", side_effect=lambda: rng.random()):
        for _ in range(trials):
            prefix = _get_random_header_prefix(lang='ru')
            counts[prefix] = counts.get(prefix, 0) + 1

    total_with_prefix = sum(cnt for pfx, cnt in counts.items() if pfx != "")
    prefix_rate = total_with_prefix / trials

    # Expected threshold is 0.188 (18.8%). Monte Carlo over 20,000 trials should stay within [17.0%, 20.5%]
    assert 0.170 <= prefix_rate <= 0.205, f"Prefix rate {prefix_rate:.4f} outside of expected range 17.0-20.5%"

    assert "Ариец - " in counts, "Prefix 'Ариец - ' was never generated"
    assert "Кобилджон - " in counts, "Prefix 'Кобилджон - ' was never generated"
    assert "Брентон Таррант - " in counts, "Prefix 'Брентон Таррант - ' was never generated"
    assert "Херобрин - " in counts, "Prefix 'Херобрин - ' was never generated"
    assert counts["Ариец - "] > 0


@pytest.mark.asyncio
async def test_main_prefixes_shop_list(isolated_test_db):
    """Verify vanity prefix shop purchase is refused without charging or writing custom_prefix."""
    import common.database
    import main

    db = isolated_test_db
    user_id = 77801
    board_id = "b"
    start_bal = 5000.0
    await common.database.add_user_global_balance(db, user_id, board_id, start_bal)

    ok, msg, new_bal = await main.execute_shop_purchase(db, user_id, board_id, "prefix")
    assert ok is False
    assert new_bal == pytest.approx(start_bal)
    assert "анонимн" in msg.lower()

    async with db.execute(
        "SELECT balance, custom_prefix, prefix_expires_at FROM Users WHERE user_id = ? AND board_id = ?",
        (user_id, board_id),
    ) as c:
        row = await c.fetchone()
    assert row[0] == pytest.approx(start_bal)
    assert row[1] is None
    assert not row[2]


@pytest.mark.asyncio
async def test_format_header_with_aryan_prefix(isolated_test_db):
    """Verify format_header renders with 'Ариец - '."""
    with patch("random.random", return_value=0.169):
        header = await format_header(
            board_id="b",
            post_num=12345,
            author_id=0,
            stream="ru",
        )
        assert "Ариец - " in header
        assert "Пост №12345" in header
