# -*- coding: utf-8 -*-
"""Wave 8 phrasebook & dark-humor expansion verification tests.

Checks real runtime invariants on:
- data/text_assets.json (UTF-8 no BOM, schema, expanded sizes, placeholder formatting,
  balanced Telegram HTML, safety & anti-neuroslop rules)
- troll_phrases.py (expanded sizes, unique additions, generation across all contexts)
- common/debuff_phrases.py (expanded sizes, unique entries, formatting & balanced HTML)
- common/criminal_phrases.py (expanded sizes >= 45, uniqueness, helper getters)
"""
from __future__ import annotations

from html.parser import HTMLParser
import json
from pathlib import Path
import re

import pytest

from common import criminal_phrases
from common import debuff_phrases
import troll_phrases

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_WAVE8_RE = re.compile(
    r"\bцп\b|лол[ияюеёйь]|лоликон|лолиц|loli|ロリコン|(?<!カ)ロリ(?!ー)|児童|幼女|未成年|"
    r"маленьк\w*\s+девоч|пиксельн\w*\s+девоч|12-летн|малолет|несовершенн|педо|"
    r"фбр|\bfbi\b|фсб|отдел\s*к|147\s*лет|пожизненн\w*\s+срок|ук\s*рф|сизо|вещдок|"
    r"детск\w*\s+утрен|нахид|фурин|2d-рабын|подвал|"
    r"вскройся|повесься|суицид|выйди\s+в\s+окно|спрыгни\s+с|сдохни|убейся|"
    r"вычислю\s+по\s+айпи|найду\s+по\s+айпи|хохол|кацап|москаль|цыган",
    re.I,
)

BANNED_SOY_PHRASES = (
    "к сожалению",
    "извините за неудобства",
    "приносим извинения",
    "уважаемый пользователь",
    "мы рады приветствовать",
    "дружном сообществе",
    "подводя итог",
    "в современном мире",
    "стоит отметить",
    "сделай вдох",
    "доверие сообщества",
    "разложит всё по полочкам",
    "разнообразить общение",
    "попавших в беду",
    "ты дома, анон",
    "добро пожаловать в тгач",
)


class _TGHTMLValidator(HTMLParser):
    ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "tg-spoiler"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t not in self.ALLOWED:
            self.errors.append(f"Unsupported tag <{tag}>")
        self.stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self.stack or self.stack[-1] != t:
            self.errors.append(f"Mismatched closing tag </{tag}> (stack={self.stack})")
            return
        self.stack.pop()


def _assert_tg_html(text: str, label: str) -> None:
    v = _TGHTMLValidator()
    v.feed(text)
    v.close()
    assert not v.errors, f"HTML errors in {label}: {v.errors}"
    assert not v.stack, f"Unclosed HTML tags in {label}: {v.stack}"


def _assert_clean_addition(text: str, label: str) -> None:
    m = FORBIDDEN_WAVE8_RE.search(text)
    assert m is None, f"Forbidden token {m.group(0)!r} in {label}: {text!r}"
    low = text.lower()
    for soy in BANNED_SOY_PHRASES:
        assert soy not in low, f"Banned slop {soy!r} in {label}: {text!r}"
    zoomer = re.search(r"кринж|клоун|вайб|дофамин|токсик|токсич|ред\s*флаг|эксперт диванного", text, re.I)
    assert zoomer is None, f"Banned zoomer slang {zoomer.group(0)!r} in {label}: {text!r}"


def test_text_assets_wave8_sizes_formatting_and_safety():
    path = ROOT / "data" / "text_assets.json"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "data/text_assets.json must be UTF-8 without BOM"
    data = json.loads(raw.decode("utf-8"))

    expected_top_mins = {
        "EARNING_NOTIFICATIONS": 33,
        "PENALTY_NOTIFICATIONS": 100,
        "CASINO_FUCK_OFF_PHRASES": 155,
        "ANIME_CMD_COOLDOWN_PHRASES": 65,
        "DEANON_COOLDOWN_PHRASES": 101,
        "POLL_CREATION_SUCCESS_PHRASES": 46,
        "POLL_VOTE_SUCCESS_PHRASES": 56,
        "IMAGE_SPAM_COOLDOWN_PHRASES": 89,
        "MOTIVATIONAL_MESSAGES": 67,
        "SITE_PROMO_PHRASES": 36,
        "FURRY_SUCCESS_PHRASES": 16,
        "COMMAND_ERROR_PHRASES": 70,
        "CYBERCHAD_RATE_LIMIT_REJECTIONS": 70,
        "CYBERCHAD_AMULET_RATE_LIMIT_REJECTIONS": 60,
    }
    for key, min_len in expected_top_mins.items():
        arr = data[key]
        assert len(arr) >= min_len, f"{key} len={len(arr)} < {min_len}"

    # Check Wave 8 tail additions on formatted/HTML lists
    for key, tail_n in (("EARNING_NOTIFICATIONS", 12), ("PENALTY_NOTIFICATIONS", 20)):
        for i, tmpl in enumerate(data[key][-tail_n:]):
            assert "{amount}" in tmpl and "{balance}" in tmpl, f"{key}[-{tail_n - i}] missing placeholders"
            rendered = tmpl.format(amount="150", balance="1200")
            _assert_tg_html(rendered, f"{key}[tail+{i}]")
            _assert_clean_addition(tmpl, f"{key}[tail+{i}]")

    for i, tmpl in enumerate(data["SITE_PROMO_PHRASES"][-10:]):
        _assert_tg_html(tmpl, f"SITE_PROMO_PHRASES[tail+{i}]")
        _assert_clean_addition(tmpl, f"SITE_PROMO_PHRASES[tail+{i}]")

    for key, min_len, tail_n in (
        ("ANIME_HOURLY_LIMIT_PHRASES", 45, 18),
        ("ALBUM_EDUCATION_PHRASES", 35, 12),
    ):
        arr = data[key]["ru"]
        assert len(arr) >= min_len, f"{key}.ru len={len(arr)} < {min_len}"
        for i, txt in enumerate(arr[-tail_n:]):
            _assert_clean_addition(txt, f"{key}.ru[tail+{i}]")

    for sub, min_len, tail_n in (
        ("neutral", 80, 12),
        ("symbolic", 45, 12),
        ("insult", 165, 22),
    ):
        arr = data["REACTION_NOTIFY_PHRASES"]["ru"][sub]
        assert len(arr) >= min_len, f"REACTION_NOTIFY_PHRASES.ru.{sub} len={len(arr)} < {min_len}"
        assert len(arr) == len(set(arr)), f"Duplicates in REACTION_NOTIFY_PHRASES.ru.{sub}"
        for i, tmpl in enumerate(arr[-tail_n:]):
            assert "{post_num}" in tmpl, f"Missing {{post_num}} in {sub}[tail+{i}]"
            tmpl.format(post_num=42)
            _assert_clean_addition(tmpl, f"REACTION_NOTIFY_PHRASES.ru.{sub}[tail+{i}]")

    # Contextual instant-reply categories expanded in Wave 8
    ctx_mins = {
        r"\b(помойка|реддит|пикабу|нормис|вк|инста|станкс|мемчики|форс)\b": (20, 12),
        r"\b(стикер|смайл|эмодзи|emoji|стикерпак|картинка|мемчик)\b": (30, 12),
        r"\b(логика|аргумент|пруф|доказательство|факт|логично|вывод|слив)\b": (39, 20),
        r"\b(оп[\s-]хуй|сажа|бамп|трипкод|ньюфаг|двач|сосач|олдфаг)\b": (33, 12),
        r"\b(красивый|урод|внешность|лицо|селфи|фотка|оцени|как я выгляжу)\b": (41, 17),
        r"\b(фурри|furry|йефф|yiff|антропоморф|фурфаг|фуррик|звери)\b": (42, 17),
        r"\b(эйчар|hr|собеседование|резюме|оффер|отклик|найм|рекрутер)\b": (43, 17),
        r"\b(маркетолог|маркетинг|таргет|контекст|лиды|трафик|конверсия|smm|смм)\b": (37, 10),
        r"\b(дизайнер|дизайн|фигма|figma|верстка|шрифт|баннер|логотип|иллюстратор)\b": (45, 17),
        r"\b(бухгалтер|бухгалтерия|налоги|ндфл|дебет|кредит|баланс|отчетность|бухгалерия)\b": (38, 10),
        r"\b(вн|vn|визуальная новелла|бесконечное лето|блтт|сая|фейт|новелла|рут|прохождение|совёнок|совенок|леной|алисой|ульяной|славей)\b": (37, 10),
        r"\b(голосов[ауи]|кружоч[еик]|гс|записал|послушай|аудио)\b": (47, 16),
        r"\b(айкью|iq|интеллект|умный|тупой|мозг|извилины|нейроны|когнитивный|деменция)\b": (48, 18),
        r"\b(омега|омеган|сыч|чухан|биомусор|чучело|петух|терпила|говноед)\b": (48, 18),
        r"\b(смерть|конец|пустота|ничто|вечность|вселенная|космос|звезды)\b": (28, 10),
        r"\b(тлен|безысходность|экзистенциальный|смысл жизни|суицид|депрессия|всё хуёво|все хуево)\b": (50, 18),
    }
    for pattern, (min_len, tail_n) in ctx_mins.items():
        arr = data["CONTEXTUAL_REPLIES"][pattern]
        assert len(arr) >= min_len, f"CONTEXTUAL_REPLIES[{pattern}] len={len(arr)} < {min_len}"
        assert len(arr) == len(set(arr)), f"Duplicates in CONTEXTUAL_REPLIES[{pattern}]"
        for i, txt in enumerate(arr[-tail_n:]):
            _assert_clean_addition(txt, f"CONTEXTUAL_REPLIES[{pattern[:20]}][tail+{i}]")

    # Safety & slop check on remaining Wave 8 top-level tails
    for key, tail_n in (
        ("CASINO_FUCK_OFF_PHRASES", 24),
        ("ANIME_CMD_COOLDOWN_PHRASES", 10),
        ("DEANON_COOLDOWN_PHRASES", 10),
        ("POLL_CREATION_SUCCESS_PHRASES", 10),
        ("POLL_VOTE_SUCCESS_PHRASES", 10),
        ("IMAGE_SPAM_COOLDOWN_PHRASES", 10),
        ("MOTIVATIONAL_MESSAGES", 10),
        ("FURRY_SUCCESS_PHRASES", 10),
        ("COMMAND_ERROR_PHRASES", 20),
        ("CYBERCHAD_RATE_LIMIT_REJECTIONS", 20),
        ("CYBERCHAD_AMULET_RATE_LIMIT_REJECTIONS", 10),
    ):
        for i, txt in enumerate(data[key][-tail_n:]):
            _assert_clean_addition(txt, f"{key}[tail+{i}]")


def test_troll_phrases_wave8_expansion():
    expected = {
        "SUBJECTS": (135, 10),
        "ACTIONS": (125, 10),
        "ADVICES": (105, 10),
        "SHORT_PHRASES": (110, 22),
        "UNIQUE_PHRASES": (155, 22),
        "CHAIN_PHRASES": (79, 18),
        "SPEED_PHRASES": (62, 10),
        "MEDIA_PHRASES": (67, 18),
    }
    for name, (min_len, tail_n) in expected.items():
        pool = getattr(troll_phrases, name)
        assert len(pool) >= min_len, f"troll_phrases.{name} len={len(pool)} < {min_len}"
        tail = pool[-tail_n:]
        assert len(tail) == len(set(tail)), f"Duplicate additions in troll_phrases.{name}"
        for i, txt in enumerate(tail):
            _assert_clean_addition(txt, f"troll_phrases.{name}[tail+{i}]")

    for ctx in ("normal", "chain", "speed", "media"):
        out = troll_phrases.get_random_troll_phrase(context_type=ctx)
        assert isinstance(out, str) and len(out.strip()) > 0


def test_debuff_phrases_wave8_expansion_and_html():
    plain_or_html = [
        ("PARTYVAN_ANNOUNCEMENTS", debuff_phrases.PARTYVAN_ANNOUNCEMENTS, 37, 16, {}),
        ("MUTE_GUN_ANNOUNCEMENTS", debuff_phrases.MUTE_GUN_ANNOUNCEMENTS, 31, 16, {}),
        ("SHIT_HIT_ANNOUNCEMENTS", debuff_phrases.SHIT_HIT_ANNOUNCEMENTS, 31, 16, {"dur_str": "2ч"}),
        ("VOMIT_HIT_ANNOUNCEMENTS", debuff_phrases.VOMIT_HIT_ANNOUNCEMENTS, 26, 16, {"dur_str": "2ч"}),
        ("CURSE_HIT_ANNOUNCEMENTS", debuff_phrases.CURSE_HIT_ANNOUNCEMENTS, 21, 16, {}),
        ("SCHIZO_HIT_ANNOUNCEMENTS", debuff_phrases.SCHIZO_HIT_ANNOUNCEMENTS, 21, 16, {}),
        ("PEPPER_SPRAY_ATTACKER_TEXTS", debuff_phrases.PEPPER_SPRAY_ATTACKER_TEXTS, 13, 8, {"penalty": 500}),
        ("PEPPER_SPRAY_VICTIM_TEXTS", debuff_phrases.PEPPER_SPRAY_VICTIM_TEXTS, 11, 8, {"penalty": 500}),
    ]
    for name, pool, min_len, tail_n, fmt_kwargs in plain_or_html:
        assert len(pool) >= min_len, f"debuff_phrases.{name} len={len(pool)} < {min_len}"
        assert len(pool) == len(set(pool)), f"Duplicates in debuff_phrases.{name}"
        for i, tmpl in enumerate(pool):
            rendered = tmpl.format(**fmt_kwargs) if fmt_kwargs else tmpl
            _assert_tg_html(rendered, f"debuff_phrases.{name}[{i}]")
        for i, tmpl in enumerate(pool[-tail_n:]):
            _assert_clean_addition(tmpl, f"debuff_phrases.{name}[tail+{i}]")


def test_criminal_phrases_wave8_expansion():
    categories = [
        ("SCOUT_FAIL_SPOTTED_PHRASES", criminal_phrases.SCOUT_FAIL_SPOTTED_PHRASES, 46),
        ("SCOUT_SUCCESS_COMMENTARY", criminal_phrases.SCOUT_SUCCESS_COMMENTARY, 45),
        ("PICKPOCKET_SILENT_SUCCESS_PHRASES", criminal_phrases.PICKPOCKET_SILENT_SUCCESS_PHRASES, 45),
        ("PICKPOCKET_LOUD_FAIL_PHRASES", criminal_phrases.PICKPOCKET_LOUD_FAIL_PHRASES, 52),
        ("HEIST_WIN_PHRASES", criminal_phrases.HEIST_WIN_PHRASES, 45),
        ("HEIST_LOSE_PHRASES", criminal_phrases.HEIST_LOSE_PHRASES, 52),
        ("LOAN_PAKHOM_COLLECTOR_PHRASES", criminal_phrases.LOAN_PAKHOM_COLLECTOR_PHRASES, 52),
        ("ARREST_DRUZHINA_PHRASES", criminal_phrases.ARREST_DRUZHINA_PHRASES, 52),
        ("LAUNDER_WASHER_PHRASES", criminal_phrases.LAUNDER_WASHER_PHRASES, 45),
    ]
    for name, pool, min_len in categories:
        assert len(pool) >= min_len, f"criminal_phrases.{name} len={len(pool)} < {min_len}"
        assert len(pool) == len(set(pool)), f"Duplicates in criminal_phrases.{name}"
        for i, txt in enumerate(pool[-10:]):
            _assert_clean_addition(txt, f"criminal_phrases.{name}[tail+{i}]")


@pytest.mark.parametrize(
    "getter_name,list_name",
    [
        ("get_scout_fail_phrase", "SCOUT_FAIL_SPOTTED_PHRASES"),
        ("get_scout_success_commentary", "SCOUT_SUCCESS_COMMENTARY"),
        ("get_pickpocket_silent_success_phrase", "PICKPOCKET_SILENT_SUCCESS_PHRASES"),
        ("get_pickpocket_loud_fail_phrase", "PICKPOCKET_LOUD_FAIL_PHRASES"),
        ("get_heist_win_phrase", "HEIST_WIN_PHRASES"),
        ("get_heist_lose_phrase", "HEIST_LOSE_PHRASES"),
        ("get_loan_pakhom_collector_phrase", "LOAN_PAKHOM_COLLECTOR_PHRASES"),
        ("get_arrest_druzhina_phrase", "ARREST_DRUZHINA_PHRASES"),
        ("get_launder_washer_phrase", "LAUNDER_WASHER_PHRASES"),
    ],
)
def test_criminal_getters_return_member(getter_name: str, list_name: str):
    res = getattr(criminal_phrases, getter_name)()
    assert res in getattr(criminal_phrases, list_name)
