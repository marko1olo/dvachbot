# -*- coding: utf-8 -*-
"""Regression tests for common/text_utils.py HTML tag regexes and data/text_assets.json."""
from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from common.text_utils import clean_html_for_tg

ROOT = Path(__file__).resolve().parent.parent
TEXT_ASSETS_PATH = ROOT / "data" / "text_assets.json"


# ---------------------------------------------------------------------------
# 1. common/text_utils.py — clean_html_for_tg prefix-collision regressions
# ---------------------------------------------------------------------------


def test_clean_html_for_tg_preserves_pre_and_allowed_tags():
    raw = (
        '<p>Intro</p>'
        '<pre>def f(x):\n    return x < 2 and x > 0</pre>'
        '<p class="lead">Mid</p>'
        '<b>bold</b> <i>italic</i> <u>under</u> <s>strike</s> '
        '<code>x = 1</code> <blockquote>quoted</blockquote>'
    )
    out = clean_html_for_tg(raw)
    assert "<pre>def f(x):\n    return x &lt; 2 and x &gt; 0</pre>" in out
    assert "<b>bold</b>" in out
    assert "<i>italic</i>" in out
    assert "<u>under</u>" in out
    assert "<s>strike</s>" in out
    assert "<code>x = 1</code>" in out
    assert "<blockquote>quoted</blockquote>" in out
    assert "Intro\n\n<pre>" in out
    assert "</pre>\n\nMid" in out


def test_clean_html_for_tg_preserves_pre_with_language_class():
    raw = '<pre class="language-python">a = 1\nb = 2</pre>'
    assert clean_html_for_tg(raw) == '<pre class="language-python">a = 1\nb = 2</pre>'


@pytest.mark.parametrize(
    "html_in,expected",
    [
        ("<p>foo</p>", "foo"),
        ('<p class="x">bar</p>', "bar"),
        ("a<p>b</p>c", "a\n\nb\n\nc"),
        ('a<p class="x">b</p>c', "a\n\nb\n\nc"),
        ("a<p/>b", "a\n\nb"),
        ("a</p >b", "a\n\nb"),
        ("a<br>b<br/>c<br />d", "a\nb\nc\nd"),
        ('a<br class="sp">b', "a\nb"),
        ("a<hr>b<hr/>c", "a\nb\nc"),
        ("a<h1>Title</h1>b", "a\nTitle\nb"),
        ("<ul><li>one</li><li>two</li></ul>", "\none\n\ntwo\n".strip()),
        ("<table><tr><td>a</td><td>b</td></tr></table>", "a | b"),
    ],
)
def test_clean_html_for_tg_converts_block_and_table_tags(html_in: str, expected: str):
    assert clean_html_for_tg(html_in) == expected


@pytest.mark.parametrize(
    "html_in,expected_not_contains,expected_contains",
    [
        # <p> must NOT collide with <pre>, <progress>, <picture>, <param>
        ("<pre>code</pre>", "\n\n", "<pre>code</pre>"),
        ("a<progress>50</progress>b", "\n\n", "a50b"),
        ("a<picture>img</picture>b", "\n\n", "aimgb"),
        ('a<param name="v">b', "\n\n", "ab"),
        # <th>/<td> must NOT collide with <thead>
        ("<table><tr><td>x</td><thead>y</thead></tr></table>", " | ", "xy"),
        # <tr> must NOT collide with <track>
        ('a</tr><track src="x">b', "\n\n", "a\nb"),
        # <li> must NOT collide with <link>
        ('a<link rel="x">b', "\n", "ab"),
        # <br> must NOT collide with <break>
        ("a<break>x</break>b", "\n", "axb"),
        # <div>/<em> must NOT collide with <divider>/<embed>
        ("a<divider>x</divider>b", "\n", "axb"),
        ('a<embed src="x">b', "\n", "ab"),
    ],
)
def test_clean_html_for_tg_no_tag_prefix_collisions(
    html_in: str, expected_not_contains: str, expected_contains: str
):
    out = clean_html_for_tg(html_in)
    assert expected_not_contains not in out
    assert expected_contains in out


# ---------------------------------------------------------------------------
# 2. data/text_assets.json — currency consistency & copy hygiene
# ---------------------------------------------------------------------------


def _load_text_assets() -> tuple[bytes, dict]:
    raw = TEXT_ASSETS_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "data/text_assets.json must be UTF-8 without BOM"
    data = json.loads(raw.decode("utf-8"))
    return raw, data


def test_text_assets_no_global_rub_code_or_symbol():
    _, data = _load_text_assets()
    rub_code_re = re.compile(r"\b(?:RUB|RUR)\b|₽")
    rub_lower_after_amount_re = re.compile(r"(?:\d|\})\s*rub\b", re.I)
    hits: list[tuple[str, str]] = []

    def _walk(obj, path: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                _walk(v, f"{path}.{k}" if path else k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _walk(v, f"{path}[{i}]")
        elif isinstance(obj, str) and (
            rub_code_re.search(obj) or rub_lower_after_amount_re.search(obj)
        ):
            hits.append((path, obj[:120]))

    _walk(data)
    assert not hits, f"Stray RUB/RUR/₽ tokens remain in data/text_assets.json: {hits[:10]}"


def test_text_assets_board_currency_sections_use_shekels_and_keep_placeholders():
    _, data = _load_text_assets()
    ruble_word_re = re.compile(
        r"\bRUB\b|\bRUR\b|₽|\bруб\.?(?!\w)|\bрубл(?:ь|я|ю|[её]м|е|и|ей|ям|ями|ях)\b",
        re.I,
    )

    for i, tmpl in enumerate(data["PUBLIC_SHAME_MESSAGES"]):
        assert not ruble_word_re.search(tmpl), f"PUBLIC_SHAME_MESSAGES[{i}] leaks RUB: {tmpl!r}"
        assert "₪" in tmpl or "шекел" in tmpl.lower(), f"PUBLIC_SHAME_MESSAGES[{i}] missing shekel"
        formatted = tmpl.format(
            masked_user="Anon [abc]",
            amount=500,
            method_name="SBER",
            masked_data="4276****1234",
            crypto_info="",
        )
        assert "500" in formatted

    for key in ("WITHDRAWAL_SCENARIOS", "WITHDRAWAL_SCENARIOS_EN"):
        for method, items in data[key].items():
            for i, tmpl in enumerate(items):
                assert not ruble_word_re.search(tmpl), f"{key}.{method}[{i}] leaks RUB: {tmpl!r}"
                formatted = tmpl.format(
                    amount=500,
                    input_data="test_addr",
                    uuid="ABCD1234",
                    date="12:00",
                )
                assert formatted.strip()
                if "{amount}" in tmpl:
                    assert "500" in formatted

    for lang in ("ru", "en", "jp"):
        tmpl = data["REFERRAL_BONUS_MESSAGES"][lang]
        assert not ruble_word_re.search(tmpl), f"REFERRAL_BONUS_MESSAGES.{lang} leaks RUB"
        assert "{balance} ₪" in tmpl
        assert "1234 ₪" in tmpl.format(balance=1234)

    for i, line in enumerate(data["SCAM_PROCESSING_STATUSES"]):
        assert not ruble_word_re.search(line), f"SCAM_PROCESSING_STATUSES[{i}] leaks RUB"

    for idx in (10, 193, 205):
        phrase = data["CASINO_FUCK_OFF_PHRASES"][idx]
        assert not ruble_word_re.search(phrase), f"CASINO_FUCK_OFF_PHRASES[{idx}] leaks RUB"
        assert "₪" in phrase or "шекел" in phrase.lower()


def test_text_assets_bureaucratic_and_lobby_copy_removed():
    raw, data = _load_text_assets()
    text = raw.decode("utf-8")

    for forbidden in (
        "канцелярией /b/ к сведению без лишних эмоций",
        "ГЕЙМЕРСКИЙ РАЗБОР",
        "Кто слился в лобби",
        "Пожалуйста, снизьте градус",
    ):
        assert forbidden not in text, f"Forbidden tame/soy copy still present: {forbidden!r}"

    # Modified reaction templates retain {post_num} and stay unique
    neutral = data["REACTION_NOTIFY_PHRASES"]["ru"]["neutral"]
    positive = data["REACTION_NOTIFY_PHRASES"]["ru"]["positive"]
    assert "{post_num}" in neutral[55] and "#42" in neutral[55].format(post_num=42)
    assert "{post_num}" in positive[366] and "#42" in positive[366].format(post_num=42)
    assert len(neutral) == len(set(neutral))
    assert len(positive) == len(set(positive))

    # Modified /vg/ short summary prompt preserves HTML instructions
    vg_prompt = data["SUMMARIZE_PROMPTS_BOARD_SHORT"][8]
    assert "Output ONLY plain text or basic HTML" in vg_prompt
    assert "<b>" in vg_prompt and "</b>" in vg_prompt

    # ROAST_PROMPTS start with informal 'Ты —' and preserve HTML rules
    for i, prompt in enumerate(data["ROAST_PROMPTS"]):
        assert prompt.startswith("Ты —"), f"ROAST_PROMPTS[{i}] should start with 'Ты —'"
        assert "Output ONLY plain text or basic HTML" in prompt
