# -*- coding: utf-8 -*-
from __future__ import annotations

import random
import re
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import contextual_flavor as cf


@pytest.fixture(autouse=True)
def _clean_flavor_state():
    cf.reset_contextual_flavor_state()
    yield
    cf.reset_contextual_flavor_state()


def _match_categories(text: str) -> list[str]:
    return [
        pat.category
        for pat, _ in cf.CONTEXTUAL_REPLY_EXTENSIONS_RU
        if pat.search(text)
    ]


class TestSanitizer:
    @pytest.mark.parametrize(
        "raw",
        [
            "> дедлок на сервере",
            "&gt; сайт упал к хуям",
            "» опять нейросеть",
            ">>123456",
            "&gt;&gt;638918",
            ">>>/b/123",
            "<blockquote>нейросеть и дедлок и sqlite</blockquote>",
            '<blockquote expandable><b>Claude и GPT</b> для тебя</blockquote>',
            "<blockquote><i>\u2060Пост №639334</i></blockquote>",
            "<blockquote expandable>обрезанная цитата про дедлок и сайт",
            "```python\nsqlite database is locked\n```",
            "смотри `deadlock` и `таймаут`",
            "<pre>watchdog timeout</pre> и <code>css html</code>",
            "https://fortune.com/article/ray-dalio-ai-predictions-2027-human-extinction.html",
            "https://ria.ru/20261230/dollar-2142344985.html?utm_source=t.me/test",
            "www.example.com/css/style.css",
            "t.me/tgach_ai_bot",
            '<a href="https://x.com/user/status/123">Source</a>',
            "/help",
            "/settings",
            "/votemute",
            "/work",
            "Запусти /votemute",
            "/ai/",
        ],
    )
    def test_excluded_contexts_do_not_trigger(self, raw: str) -> None:
        assert _match_categories(raw) == [], f"Unexpected match for {raw!r}: {_match_categories(raw)}"

    def test_greentext_stripped_while_non_quote_line_survives(self) -> None:
        text = "> дедлок\n> нейросеть\nа вот сайт тормозит"
        assert cf.sanitize_text_for_contextual_trigger(text) == "а вот сайт тормозит"
        assert _match_categories(text) == ["frontend_site"]

    def test_long_copypasta_is_skipped(self) -> None:
        long_text = "нейросеть " + ("обычный текст " * 60)
        assert len(long_text) > cf.MAX_TRIGGER_TEXT_LEN
        assert cf.sanitize_text_for_contextual_trigger(long_text) == ""
        assert _match_categories(long_text) == []

        many_lines = "\n".join(f"строка {i}" for i in range(cf.MAX_TRIGGER_LINES + 1)) + "\nдедлок"
        assert cf.sanitize_text_for_contextual_trigger(many_lines) == ""
        assert _match_categories(many_lines) == []

    def test_reply_echo_exact_and_truncated_blocked_and_counted_once(self) -> None:
        sample_reply = cf.CONTEXTUAL_REPLY_EXTENSIONS_RU[0][1][0]
        assert cf.sanitize_text_for_contextual_trigger(sample_reply) == ""
        cf.reset_contextual_flavor_state()

        longer_reply = max(
            (r for _, reps in cf.CONTEXTUAL_REPLY_EXTENSIONS_RU for r in reps),
            key=len,
        )
        truncated_echo = longer_reply[:55]

        target: dict = {}
        cf.install_contextual_reply_extensions(target)
        matched = any(pat.search(truncated_echo) for pat in target)
        assert not matched
        assert cf.get_contextual_flavor_stats()["echo_blocked"] == 1

    def test_zero_width_chars_are_stripped(self) -> None:
        text = "\u200b\u2060Пост №639334\u200b"
        assert cf.sanitize_text_for_contextual_trigger(text) == ""


class TestFalsePositiveSuppression:
    @pytest.mark.parametrize(
        "text",
        [
            "потому что ты проклят и должен долго-долго страдать",
            "Живи долго и счастливо!",
            "Киберчед, раскидай базу что тут обсуждали!",
            "База",
            "Рисовка огонь, композиция — база.",
            "Загеси4 очередной раз доказал что единственный Happiness",
            "проверяй",
            "Тест",
            "Нет, не видим",
            "видимо проблемы у админа были",
            "Перейти к началу, скрыть заголовок",
            "ебу тебя в очко, хвост и гриву",
            "Дипломат, воин и стратег.",
            "КАК Я И ХОТЕЛ !!!! СПАСИБО ДЕДУШКА МОРОЗ",
            "Симиха на новый год морозится",
            "начать с доброго ТГАЧА без духоты",
            "Читай на здоровье",
            "Фапай на здоровье",
            "а я устал буду отдыхать",
            "с инстаграма сюда каловую массу таскает, ДОКОЛЕ?",
            "Это тебе не социалист Абузьян.",
            "ВНЕЗАПНЫЙ НОВОГОДНИЙ ДОЖДЬ ИЗ ШЕКЕЛЕЙ!",
            "и забирай /ny_gift, пока налоговая бухает!",
            "Я не бухал",
            "Я в качалке и я не бухаю",
            "Прямой эфир с передовой шитпостинга",
            "Вы мои посты видите?",
            "В первую очередь.",
            "сейчас 256гб базовая память телефона",
            "Число погибших в результате атак",
            "выражается в процентах",
            "И ради 1 слова нужно было использовать вхиспер",
            "И наказал за слова",
            "Многие фразы что я кидаю подсмотрел",
            "Мне кажется девушки не любят парней",
            "И тебя друк. Правда у меня еще утро 31",
            "уверен что новый год я проведу дома",
            "вернуть ево нельзя",
            "Админ опять нарушает правила математики",
            "Че за зелено белый флаг",
            "команда /ny_gift всё ещё работает",
            "языковые настройки и часовой пояс",
            "Я думал всех на шашлык пустил",
            "клещи рояль",
            "я слушаю музыку Кибервайфу в стиле Kawai",
            "второй раз не смешно",
            "Не нравится атмосфера",
            "наконец то айфоновский дизайн глаза не мозолит",
            "оценили в 890 млн рублей",
            "переведи число что получилось в доллары",
            "Я не наркоман. Я не сплю.",
            "Они и бесплатными никому не нужны",
            "выйди в окно",
            "Буду из окна ждать с ружьем.",
            "скажи его юзернейм в телеге",
            "Купите телеграм премиум",
            "Не просто пидорусский, а аж модель",
            "скачал бобер впн зашёл в даркнет",
            "++Протокол исполнения++ *Грызь-грызь*",
            "Повысил ставки",
            "БЕСПЛАТНАЯ РУЛЕТКА /leave",
        ],
    )
    def test_wave29_live_false_positives_do_not_match(self, text: str) -> None:
        assert _match_categories(text) == [], f"False positive on {text!r}: {_match_categories(text)}"

    def test_targeted_homonyms_do_not_hit_wrong_categories(self) -> None:
        assert "commute_heat" not in _match_categories("продолжать платить Анальной пробке зарплату")
        assert "polls" not in _match_categories("в первом варианте баба ушла")


class TestTruePositivesAndContracts:
    @pytest.mark.parametrize(
        ("text", "expected_category"),
        [
            ("дедлок", "deadlock_hang"),
            ("сайт", "frontend_site"),
            ("вайб", "flavor_vibe"),
            ("кодировка", "encoding_mojibake"),
            ("нейросеть написала говнокод", "ai_llm"),
            ("курс доллара опять вырос", "currency_prices"),
            ("тягач лежит второй час", "site_outage_cache"),
            ("меня в мут сунуло на 5 минут", "moderation_bans"),
            ("опять shadowmute прилетел", "moderation_bans"),
            ("зашёл а там новые поломки и баги", "bugs_fixes"),
            ("а вот ты в кредит полезешь", "loans_debt"),
            ("опять дедлайн горит", "office_work"),
            ("sqlite database is locked", "sqlite_db"),
            ("в казино всё слил", "gambling"),
            ("5 раз умолял сделать вотемут", "votemute_appeals"),
            ("снова поймал 429 too many requests", "tg_api_limits"),
            ("третий день бессонница", "insomnia"),
            ("пойду в пятёрочку за кефиром", "supermarkets"),
            ("в метро опять давка", "commute_heat"),
            ("вчера бухал до утра", "alcohol"),
        ],
    )
    def test_relevant_posts_still_match(self, text: str, expected_category: str) -> None:
        cats = _match_categories(text)
        assert expected_category in cats, f"Expected {expected_category} for {text!r}, got {cats}"

    def test_categories_are_unique_and_pure_list_is_idempotent(self) -> None:
        cats = [pat.category for pat, _ in cf.CONTEXTUAL_REPLY_EXTENSIONS_RU]
        assert len(cats) == len(set(cats))
        assert all(isinstance(pat.pattern, str) and pat.pattern for pat, _ in cf.CONTEXTUAL_REPLY_EXTENSIONS_RU)
        for _ in range(3):
            assert "deadlock_hang" in _match_categories("дедлок")

    def test_runtime_cooldowns_and_reply_diversity(self) -> None:
        target: dict = {}
        existing = re.compile(r"\bexisting-only\b", re.IGNORECASE)
        target[existing] = ["existing reply"]

        cf.install_contextual_reply_extensions(
            target,
            topic_cooldown_sec=1800.0,
            global_cooldown_sec=180.0,
        )
        keys = list(target)
        assert existing in target
        assert keys[-1] is existing

        ai_pat = next(k for k in target if getattr(k, "category", None) == "ai_llm")
        site_pat = next(k for k in target if getattr(k, "category", None) == "frontend_site")
        ai_replies = target[ai_pat]
        assert isinstance(ai_replies, list)
        assert len(ai_replies) >= 6

        # Trigger at t=1000
        assert ai_pat.search("нейросеть сломалась", now=1000.0) is not None
        # Blocked by global cooldown at t=1060 (other topic)
        assert site_pat.search("сайт глючит", now=1060.0) is None
        # Other topic allowed after global cooldown at t=1200
        assert site_pat.search("сайт глючит", now=1200.0) is not None
        # Same topic still blocked by topic cooldown at t=1500
        assert ai_pat.search("нейросеть опять", now=1500.0) is None
        # Same topic allowed again after topic cooldown at t=2900
        assert ai_pat.search("нейросеть снова", now=2900.0) is not None

        stats = cf.get_contextual_flavor_stats()
        assert stats["triggered"] == 3
        assert stats["cooldown_global"] == 1
        assert stats["cooldown_topic"] == 1

        # Anti-repeat diversity when caller uses random.choice(replies)
        rng = random.Random(42)
        picks = [rng.choice(ai_replies) for _ in range(min(len(ai_replies), cf.REPLY_HISTORY_SIZE + 1))]
        assert len(picks) == len(set(picks)), f"Repeated replies in consecutive draws: {picks}"
        # Iteration and slicing still expose exact strings in original order
        assert len(list(ai_replies)) == len(ai_replies)
        assert len(ai_replies[:]) == len(ai_replies)

    def test_match_contextual_flavor_helper(self) -> None:
        hit1 = cf.match_contextual_flavor("нейросеть сдохла", enforce_cooldown=True, now=100.0)
        assert hit1 is not None and hit1[0] == "ai_llm" and isinstance(hit1[1], str) and hit1[1]
        assert cf.match_contextual_flavor("нейросеть сдохла", enforce_cooldown=True, now=200.0) is None
        assert cf.match_contextual_flavor("> нейросеть сдохла", enforce_cooldown=True, now=5000.0) is None

    def test_performance_on_500_posts_stays_fast(self) -> None:
        target: dict = {}
        cf.install_contextual_reply_extensions(target)
        sample_posts = [
            f"обычный пост номер {i} без триггеров но с парой слов и пробелами"
            for i in range(500)
        ]
        t0 = time.monotonic()
        for post in sample_posts:
            for pat in target:
                pat.search(post)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Too slow: {elapsed:.2f}s for 500 posts"
