# -*- coding: utf-8 -*-
from common.anon_identity import generate_anon_name, get_anon_id
from common.chart_lock import matplotlib_guard
from common.cyberchad_coordinator import AI_AUTHOR_IDS, is_mimicry_uid

import contextlib
import datetime as _dt
import html
import io
import json
import logging
import math
import os
import random
import re
import sqlite3
import time
import warnings
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import matplotlib
matplotlib.use('Agg')
import matplotlib.font_manager as _fm
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.patches import FancyBboxPatch
import numpy as np
import pandas as pd
import seaborn as sns

warnings.filterwarnings("ignore", category=UserWarning, module="matplotlib")
warnings.filterwarnings("ignore", message=".*Glyph.*")
logging.getLogger("matplotlib").setLevel(logging.WARNING)
logging.getLogger("matplotlib.category").setLevel(logging.WARNING)

_CHART_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Unified Telegram-Mobile Dark Neon Design System (aligned with stats_v2.py)
# ---------------------------------------------------------------------------
MSK_OFFSET_SEC = 10800
MSK_TZ = _dt.timezone(_dt.timedelta(hours=3))
MIN_VALID_TS = 1577836800.0  # 2020-01-01 UTC — excludes ts=1000 outliers
CHART_DPI = 115  # Matches Telegram ~1280px native photo width (~1242px, ~3.4 MB total)

THEME_BG = "#0b0f17"
THEME_CARD = "#131924"
THEME_BORDER = "#1f293d"
THEME_GRID = "#1a2333"
TEXT_MAIN = "#f1f5f9"
TEXT_MUTED = "#94a3b8"
TEXT_DIM = "#64748b"

ACCENT_CYAN = "#00f0ff"
ACCENT_ROSE = "#ff2d6f"
ACCENT_MINT = "#2dd47a"
ACCENT_AMBER = "#ffb020"
ACCENT_VIOLET = "#a855f7"
ACCENT_BLUE = "#38bdf8"

PALETTE_MULTI = [
    ACCENT_CYAN,
    ACCENT_ROSE,
    ACCENT_MINT,
    ACCENT_AMBER,
    ACCENT_VIOLET,
    ACCENT_BLUE,
    "#f97316",
    "#ec4899",
    "#14b8a6",
    "#94a3b8",
]

SNS_THEME_RC = {
    "axes.facecolor": THEME_CARD,
    "figure.facecolor": THEME_BG,
    "savefig.facecolor": THEME_BG,
    "savefig.edgecolor": "none",
    "axes.edgecolor": THEME_BORDER,
    "axes.linewidth": 0.9,
    "text.color": TEXT_MAIN,
    "axes.labelcolor": TEXT_MUTED,
    "xtick.color": TEXT_MUTED,
    "ytick.color": TEXT_MUTED,
    "grid.color": THEME_GRID,
    "grid.linestyle": "--",
    "grid.linewidth": 0.7,
    "grid.alpha": 0.65,
    "legend.facecolor": THEME_CARD,
    "legend.edgecolor": THEME_BORDER,
    "legend.labelcolor": TEXT_MAIN,
    "font.family": "sans-serif",
    "font.size": 9.5,
}

HEAT_MINT = LinearSegmentedColormap.from_list(
    "tgach_mint", ["#0b0f17", "#0d2b24", "#125c42", "#1fa866", "#2dd47a", "#86efac"]
)
HEAT_HEAT = LinearSegmentedColormap.from_list(
    "tgach_heat", ["#0b0f17", "#231238", "#6d1a4c", "#c8235d", "#ff6b35", "#ffb020"]
)

# ---------------------------------------------------------------------------
# SSOT Chart Registry (drives generation AND periodic_publisher.CAPTIONS)
# ---------------------------------------------------------------------------
ALBUM_HEADERS: tuple[tuple[str, str], ...] = (
    ("⚡", "Еженедельная статистика — Пульс и Активность (Часть 1/4)"),
    ("🧠", "Социология, Тексты и Богатство (Часть 2/4)"),
    ("🔥", "Ритмы, Реакции и Экономика Абу (Часть 3/4)"),
    ("🏆", "Войны, ИИ-каст и Итоги недели (Часть 4/4)"),
)

CHART_REGISTRY: tuple[dict[str, Any], ...] = (
    # Album 1 (1-10)
    {"num": 1, "file": "1_posts.png", "title": "Объем постов по дням (30д)"},
    {"num": 2, "file": "2_wau.png", "title": "Активные авторы по неделям (60д)"},
    {"num": 3, "file": "3_toxicity.png", "title": "Доля мата по дням (30д)"},
    {"num": 4, "file": "4_top_schizos.png", "title": "Топ-10 самых активных анонов (30д)"},
    {"num": 5, "file": "5_provocateurs.png", "title": "Топ-15 главных байтеров (30д)"},
    {"num": 6, "file": "6_post_length.png", "title": "Длина постов и профиль чтива (30д)"},
    {"num": 7, "file": "7_night_owls.png", "title": "Клуб полуночников 01–06 МСК (30д)"},
    {"num": 8, "file": "8_media_breakdown.png", "title": "Форматы контента: все 10 типов (30д)"},
    {"num": 9, "file": "9_dialogue_level.png", "title": "Диалоги и скорость ответов (30д)"},
    {"num": 10, "file": "10_heatmap.png", "title": "Тепловая карта 7×24 с трендом (30д, МСК)"},
    # Album 2 (11-20)
    {"num": 11, "file": "11_echo_chambers.png", "title": "Граф социальных пузырей (30д)"},
    {"num": 12, "file": "12_pagerank.png", "title": "Топ-10 центров внимания (30д)"},
    {"num": 13, "file": "13_circlejerk.png", "title": "Топ-10 взаимных дуэтов (30д)"},
    {"num": 14, "file": "14_sessions.png", "title": "Длина непрерывного залипания (30д)"},
    {"num": 15, "file": "15_meme_radar.png", "title": "Мем-радар: взлетающие слова (7д vs пред. 7д)"},
    {"num": 16, "file": "16_top_words.png", "title": "Частотный словарь: топ-25 слов (30д)"},
    {"num": 17, "file": "17_sentiment.png", "title": "Индекс Базы и Сажи по тексту (30д)"},
    {"num": 18, "file": "18_lexical_diversity.png", "title": "Богатство словаря топ-10 авторов (30д)"},
    {"num": 19, "file": "19_boards.png", "title": "Экосистема разделов вне /b/ (30д)"},
    {"num": 20, "file": "20_lorenz.png", "title": "Неравенство богатства: Лоренц и Джини (₪)"},
    # Album 3 (21-30)
    {"num": 21, "file": "21_heatmap_90.png", "title": "Долгий ритм: 7×24 за 90 дней (МСК)"},
    {"num": 22, "file": "22_ridge_weekday.png", "title": "Суточный профиль по дням недели (90д, МСК)"},
    {"num": 23, "file": "23_activity_clock.png", "title": "Часовой циферблат активности (90д, МСК)"},
    {"num": 24, "file": "24_calendar_180.png", "title": "Календарь активности (26 нед, МСК)"},
    {"num": 25, "file": "25_cumulative.png", "title": "Кумулятивный рост архива постов"},
    {"num": 26, "file": "26_reply_depth.png", "title": "Глубина веток дискуссии (30д)"},
    {"num": 27, "file": "27_radar.png", "title": "Радар здоровья борды (30д)"},
    {"num": 28, "file": "28_reaction_war.png", "title": "Война реакций: люди vs мимики (30д)"},
    {"num": 29, "file": "29_abu_economy.png", "title": "Экономика Абу: эмиссия и сжигание (30д)"},
    {"num": 30, "file": "30_cohorts.png", "title": "Когорты новых авторов (13 нед)"},
    # Album 4 (31-40)
    {"num": 31, "file": "31_boards_weekly.png", "title": "Динамика досок по неделям (12 нед)"},
    {"num": 32, "file": "32_streak_champions.png", "title": "Стрик-чемпионы: дни подряд (60д)"},
    {"num": 33, "file": "33_velocity.png", "title": "Темп борды: сутки и пиковый час (30д, МСК)"},
    {"num": 34, "file": "34_retention.png", "title": "Новые vs вернувшиеся авторы (12 нед)"},
    {"num": 35, "file": "35_bump_chart.png", "title": "Гонка лидеров: топ-5 авторов (8 нед)"},
    {"num": 36, "file": "36_chronotype.png", "title": "Хронотипы анонов (30д, МСК)"},
    {"num": 37, "file": "37_ai_cast_lab.png", "title": "ИИ-каст, голосовые и муз-роасты (30д)"},
    {"num": 38, "file": "38_emoji_board.png", "title": "Топ-20 эмодзи в постах (30д)"},
    {"num": 39, "file": "39_combat_lootboxes.png", "title": "Нелетальные войны и лутбоксы"},
    {"num": 40, "file": "40_ai_digest.png", "title": "Итоги недели и доска рекордов"},
)


def build_weekly_captions(summary: Optional[dict[str, Any]] = None) -> list[str]:
    """Builds Telegram album captions directly from CHART_REGISTRY (SSOT), optionally enriched with live KPIs."""
    summary_lines: dict[int, str] = {}
    if isinstance(summary, dict) and summary:
        p7 = f"{int(summary.get('posts_7d') or 0):,}".replace(",", " ")
        dp = float(summary.get("delta_posts") or 0.0)
        u7 = int(summary.get("uniq_7d") or 0)
        du = float(summary.get("delta_wau") or 0.0)
        peak = str(summary.get("peak_short") or "—")
        summary_lines[0] = f"📈 <i>7д: {p7} пст ({dp:+.0f}%) · {u7} авт. ({du:+.0f}%) · пик {html.escape(peak)}</i>"

        tw = summary.get("top_words_clean") or []
        tw_txt = ", ".join(html.escape(str(w)) for w in tw[:3]) if tw else "—"
        tox = float(summary.get("toxic_pct") or 0.0)
        top_a = html.escape(str(summary.get("top_label") or "—"))
        top_c = int(summary.get("top_cnt") or 0)
        summary_lines[1] = f"💬 <i>Слова: {tw_txt} · мат {tox:.1f}% · лидер {top_a} ({top_c})</i>"

        hrx = int(summary.get("human_rx_7d") or 0)
        mrx = int(summary.get("mimic_rx_7d") or 0)
        pcnt = int(summary.get("pay_count_7d") or 0)
        pvol = _fmt_num(float(summary.get("pay_vol_7d") or 0.0))
        fund = _fmt_num(float(summary.get("abu_fund") or 0.0))
        summary_lines[2] = f"💰 <i>Реакции: {hrx}/{mrx} мим. · /pay: {pcnt} ({pvol} ₪) · Яхта: {fund} ₪</i>"

        drp = int(summary.get("drops_7d") or 0)
        vm = int(summary.get("votemutes_7d") or 0)
        auc = int(summary.get("auctions_7d") or 0)
        v_cnt = int(summary.get("voices_7d") or 0)
        summary_lines[3] = f"🏆 <i>7д: дропы {drp} · вотумы {vm} · аукционы {auc} · войсы {v_cnt}</i>"

    captions: list[str] = []
    for chunk_idx in range(4):
        start = chunk_idx * 10
        chunk = CHART_REGISTRY[start : start + 10]
        if not chunk:
            continue
        icon, heading = ALBUM_HEADERS[chunk_idx]
        lines = [f"{icon} <b>{heading}</b> {icon}"]
        if chunk_idx in summary_lines:
            lines.append(summary_lines[chunk_idx])
        lines.append("")
        for entry in chunk:
            lines.append(f"{entry['num']}. {entry['title']}")
        lines.append("")
        lines.append("Смотри графики в альбоме 👇" if chunk_idx < 3 else "Финал еженедельного отчета! Полная хроника — сообщением следом 🚀")
        text = "\n".join(lines)
        if len(text) > 1000:
            text = text[:990].rstrip() + "…"
        captions.append(text)
    return captions


# ---------------------------------------------------------------------------
# Stopwords & Precompiled Regexes (fast, unified RU + EN)
# ---------------------------------------------------------------------------
RU_STOP = frozenset({
    'и', 'в', 'во', 'не', 'что', 'он', 'на', 'я', 'с', 'со', 'как', 'а', 'то', 'все', 'всё', 'всех', 'всем', 'всеми',
    'она', 'оно', 'они', 'так', 'его', 'её', 'ее', 'их', 'но', 'да', 'ты', 'вы', 'мы', 'к', 'ко', 'у', 'же', 'за',
    'бы', 'по', 'только', 'мне', 'меня', 'мной', 'тебе', 'тебя', 'тобой', 'вам', 'вас', 'нами', 'нам', 'него', 'неё',
    'него', 'ним', 'ней', 'них', 'ими', 'им', 'ей', 'ему', 'было', 'была', 'были', 'быть', 'будет', 'будут', 'будем',
    'вот', 'от', 'ото', 'еще', 'ещё', 'нет', 'о', 'об', 'обо', 'из', 'изо', 'уже', 'до', 'этого', 'этой', 'эти', 'эту',
    'это', 'этот', 'эта', 'этом', 'этими', 'этих', 'тот', 'та', 'те', 'того', 'той', 'тем', 'тех', 'где', 'кто', 'кого',
    'кому', 'кем', 'чем', 'чего', 'чему', 'есть', 'если', 'или', 'либо', 'ком', 'чтобы', 'чтоб', 'для', 'без', 'через',
    'после', 'потому', 'про', 'почему', 'зачем', 'очень', 'просто', 'тут', 'там', 'когда', 'даже', 'всегда', 'тоже',
    'какой', 'какая', 'какие', 'какое', 'каких', 'каким', 'свой', 'свои', 'своих', 'свою', 'своей', 'своем', 'свое',
    'твой', 'твоя', 'твою', 'твои', 'твоих', 'твое', 'твоё', 'твоего', 'твоей', 'наш', 'наша', 'наши', 'ваш', 'ваша',
    'под', 'над', 'перед', 'при', 'всего', 'один', 'одна', 'одно', 'два', 'три', 'можно', 'надо', 'может', 'могут',
    'потом', 'больше', 'меньше', 'вообще', 'себя', 'себе', 'собой', 'который', 'которая', 'которые', 'которое',
    'которых', 'такой', 'такая', 'такие', 'такое', 'таких', 'пока', 'лучше', 'хуже', 'сейчас', 'здесь', 'хотя',
    'также', 'теперь', 'нужно', 'нужен', 'нужна', 'будто', 'каждый', 'каждая', 'около', 'возле', 'снова', 'опять',
    'назад', 'прямо', 'просто', 'типа', 'короче', 'вроде', 'разве', 'между', 'почти', 'давай', 'значит', 'походу',
    'кстати', 'ладно', 'ведь', 'либо', 'куда', 'откуда', 'сюда', 'туда', 'никогда', 'всегда', 'иногда', 'тебя', 'себе',
    'каких', 'самый', 'самая', 'самые', 'самое', 'очень', 'много', 'мало', 'лишь', 'весь', 'вся', 'всю', 'чуть',
    'раз', 'уже', 'нее', 'сразу', 'того', 'этом', 'поэтому', 'потому', 'как', 'знает', 'знаю', 'знал', 'сказал',
    # URLs, HTML tags, bot internals & AI persona names
    'http', 'https', 'www', 'com', 'ru', 'org', 'net', 'href', 'html', 'code', 'emoji', 'span', 'div', 'class', 'style',
    'br', 'li', 'ul', 'ol', 'pre', 'img', 'src', 'width', 'height', 'alt', 'title', 'target', 'blank', 'rel',
    'noopener', 'noreferrer', 'data', 'tgach', 'тгач', 'chatbot', 'dvach', 'dvachbot', 'bot', 'id', 'user', 'author',
    'posts', 'post', 'thread', 'board', 'text', 'type', 'message', 'telegram', 'entities', 'url', 'anon', 'анон',
    'анонимус', 'анона', 'анонов', 'анону', 'киберчед', 'киберчеда', 'киберчеду', 'киберчедом', 'вайфу', 'дознаватель',
    'олдфаг', 'думер', 'шизик', 'абу',
})

EN_STOP = frozenset({
    'the', 'and', 'for', 'that', 'this', 'with', 'from', 'have', 'been', 'will', 'would', 'could', 'should',
    'about', 'into', 'your', 'just', 'like', 'what', 'when', 'where', 'which', 'their', 'there', 'they', 'them',
    'then', 'than', 'only', 'also', 'more', 'most', 'some', 'such', 'other', 'over', 'very', 'after', 'before',
    'because', 'being', 'does', 'doing', 'done', 'here', 'even', 'much', 'still', 'part', 'analyzed', 'forensic',
    'report', 'cringe', 'info', 'debug', 'error', 'prefixes', 'prefix', 'injections', 'injection', 'signatures',
    'signature', 'entry', 'exit', 'take', 'profit', 'zone', 'price', 'reason', 'buy', 'sell', 'usdt', 'btc',
    'eth', 'sol', 'xmr', 'ltc', 'trx', 'trc', 'ton', 'sim', 'pnl', 'gross', 'net', 'limit', 'stop', 'true', 'false',
    'none', 'null', 'json', 'file', 'photo', 'video', 'voice', 'audio', 'sticker', 'caption', 'media',
})

ALL_STOP_WORDS = RU_STOP | EN_STOP

_HTML_TAG_RE = re.compile(r'<[^>]+>')
_WORD_RE = re.compile(r'[a-zA-Zа-яА-ЯёЁ]{4,}')
_SWEAR_RE = re.compile(r'(?:хуй|хуе|хуя|бля|пизд|еба|пидор|гандон|шлюх|мудак)')
_NEG_RX_EMOJIS = frozenset({'👎', '🤡', '💩', '🤮', '😱', '🖕', '😒', '🙄', '😡', '🤬', 'сажа'})
_MEDIA_TYPE_ORDER = ('text', 'photo', 'video', 'voice', 'media_group', 'animation', 'sticker', 'audio', 'video_note', 'document', 'other')
_MEDIA_LABELS = {
    'text': 'Текст',
    'photo': 'Фото',
    'video': 'Видео',
    'voice': 'Голосовые',
    'media_group': 'Альбомы',
    'animation': 'GIF / WebM',
    'sticker': 'Стикеры',
    'audio': 'Аудио',
    'video_note': 'Кружки',
    'document': 'Файлы',
    'other': 'Прочее',
}

_SENTIMENT_POS_PREFIXES = (
    'баз', 'годн', 'шедевр', 'истин', 'факт', 'правд', 'канон', 'верн', 'правильн',
    'двачу', 'тричу', 'плюсу', 'плюсан', 'соглас', 'одобря', 'поддержив', 'подпишус', 'рекаю', 'рекоменд',
    'норм', 'нормас', 'нормальн', 'найс', 'гуд', 'вин', 'винрар', 'эпик', 'затащ', 'тащ',
    'мощн', 'мощь', 'гени', 'божеств', 'богич', 'великолеп', 'великан', 'титан',
    'слон', 'слоняр', 'гигачад', 'чад', 'сигм', 'альфа', 'красав', 'батя', 'батян', 'легенд',
    'имб', 'пушк', 'огнищ', 'вышк', 'сочн', 'смачн', 'зачет', 'зачёт', 'четк', 'чётк',
    'ништ', 'ништяк', 'зашибис', 'разъеб', 'разъёб', 'лампов', 'лампот', 'душевн', 'атмосфер',
    'уютн', 'кайф', 'балд', 'чилл', 'расслаб', 'милот', 'няш', 'кавай', 'кек', 'рофл',
    'вголос', 'голосин', 'орнул', 'орут', 'орешь', 'орёшь', 'орали', 'проорал', 'проору',
    'ржу', 'ржем', 'ржём', 'смешн', 'смехот', 'достав', 'угар', 'угор', 'лол',
    'золот', 'платин', 'бриллиант', 'жемчуж', 'респект', 'уваж', 'жиз', 'вайб', 'топч', 'топов',
    'охуен', 'ахуен', 'пиздат', 'заебис', 'заебок', 'люблю', 'обожа', 'спасибо', 'благодар',
    'добро', 'приятн', 'радует', 'нравит',
)
_SENTIMENT_NEG_PREFIXES = (
    'саж', 'зашквар', 'срач', 'срут', 'срет', 'срёт', 'срали', 'батхерт', 'батхёрт',
    'попобол', 'бомб', 'порва', 'рвет', 'рвёт', 'рвут', 'маня', 'шиз', 'слил', 'слив',
    'попущ', 'опущ', 'обоср', 'обосс', 'соев', 'сояк', 'куколд', 'чухан', 'чушк',
    'нищук', 'нищ', 'кукарек', 'петух', 'петуш', 'гной', 'раков', 'ракует', 'чмо',
    'чмон', 'чмыр', 'гнид', 'мраз', 'мразот', 'вырод', 'уеб', 'уёб', 'параш', 'шлак',
    'позор', 'говн', 'хуйн', 'хует', 'хуес', 'хуёс', 'пидор', 'пидар', 'пидарас',
    'пидорас', 'сук', 'сучар', 'урод', 'туп', 'дебил', 'долбоеб', 'долбоёб', 'даун',
    'ебат', 'ебет', 'ебёт', 'ебут', 'ебал', 'заеб', 'выеб', 'доеб', 'хуй', 'нахуй',
    'похуй', 'охуел', 'бля', 'пиздец', 'пиздабол',
)
_POS_WORD_RE = re.compile(r'\b(?:' + '|'.join(sorted(_SENTIMENT_POS_PREFIXES, key=len, reverse=True)) + r')[а-яёa-z0-9]*')
_NEG_WORD_RE = re.compile(r'\b(?:' + '|'.join(sorted(_SENTIMENT_NEG_PREFIXES, key=len, reverse=True)) + r')[а-яёa-z0-9]*')

# Clean base-emoji extraction (explicitly EXCLUDES \uFE0F, \uFE0E, \u200D, skin-tone modifiers \U0001F3FB-\U0001F3FF)
_BASE_EMOJI_RE = re.compile(
    "["
    "\U0001F600-\U0001F64F"
    "\U0001F300-\U0001F3FA"
    "\U0001F400-\U0001F5FF"
    "\U0001F680-\U0001F6FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA70-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "\u231A-\u231B"
    "\u23E9-\u23EC"
    "\u23F0-\u23F3"
    "]"
)
_SKIP_MODIFIER_CODEPOINTS = frozenset(range(0x1F3FB, 0x1F400)) | {0xFE0F, 0xFE0E, 0x200D, 0x20E3}

_EMOJI_FONT_CACHE: Optional[_fm.FontProperties] = None
_EMOJI_FONT_CHECKED = False


def _get_emoji_font() -> Optional[_fm.FontProperties]:
    global _EMOJI_FONT_CACHE, _EMOJI_FONT_CHECKED
    if _EMOJI_FONT_CHECKED:
        return _EMOJI_FONT_CACHE
    _EMOJI_FONT_CHECKED = True
    for fp in (
        r'C:\Windows\Fonts\seguiemj.ttf',
        r'C:\Windows\Fonts\seguisym.ttf',
        '/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf',
        '/usr/share/fonts/noto/NotoColorEmoji.ttf',
        '/usr/share/fonts/truetype/ancient-scripts/Symbola.ttf',
        '/System/Library/Fonts/Apple Color Emoji.ttc',
    ):
        if os.path.exists(fp):
            try:
                _EMOJI_FONT_CACHE = _fm.FontProperties(fname=fp)
                break
            except Exception:
                continue
    return _EMOJI_FONT_CACHE


def _normalize_emoji(raw: str) -> str:
    """Normalizes emoji by removing VS15/VS16, ZWJ, keycap, and skin-tone modifiers."""
    if not raw:
        return ""
    cleaned = "".join(ch for ch in str(raw) if ord(ch) not in _SKIP_MODIFIER_CODEPOINTS)
    return cleaned.strip()


def _extract_clean_emojis(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    for ch in _BASE_EMOJI_RE.findall(text):
        if ord(ch) not in _SKIP_MODIFIER_CODEPOINTS:
            out.append(ch)
    return out


# ---------------------------------------------------------------------------
# DB Connection & Schema Helpers (strictly read-only by default)
# ---------------------------------------------------------------------------
def connect_stats_db(uri_path=None, timeout=15.0):
    if uri_path is None:
        from pathlib import Path
        from common.config import DB_NAME
        db_str = str(DB_NAME)
        if db_str == ":memory:" or db_str.startswith("file:"):
            uri_path = db_str
        else:
            uri_path = f"file:{Path(db_str).as_posix()}?mode=ro"
    is_uri = str(uri_path).startswith("file:")
    conn = sqlite3.connect(uri_path, uri=is_uri, timeout=timeout)
    try:
        try:
            conn.execute('PRAGMA journal_mode=WAL;')
            conn.execute('PRAGMA synchronous=NORMAL;')
            conn.execute('PRAGMA busy_timeout=15000;')
            if is_uri and "mode=ro" in str(uri_path):
                conn.execute('PRAGMA query_only=ON;')
        except Exception:
            pass
        return conn
    except Exception:
        conn.close()
        raise


def dict_factory(cursor, row):
    d = {}
    for idx, col in enumerate(cursor.description):
        d[col[0]] = row[idx]
    return d


def _table_exists(c: sqlite3.Cursor, name: str) -> bool:
    try:
        c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,))
        return c.fetchone() is not None
    except Exception:
        return False


def _table_columns(c: sqlite3.Cursor, name: str) -> set[str]:
    if not _table_exists(c, name):
        return set()
    try:
        c.execute(f'PRAGMA table_info("{name}")')
        rows = c.fetchall()
        cols: set[str] = set()
        for r in rows:
            if isinstance(r, dict):
                cols.add(str(r.get('name', '')))
            elif r and len(r) > 1:
                cols.add(str(r[1]))
        return cols
    except Exception:
        return set()


def _msk_dt_sql(col: str = "timestamp") -> str:
    return f"datetime({col} + {MSK_OFFSET_SEC}, 'unixepoch')"


def _msk_date_sql(col: str = "timestamp") -> str:
    return f"date({col} + {MSK_OFFSET_SEC}, 'unixepoch')"


def _msk_hour_sql(col: str = "timestamp") -> str:
    return f"cast(strftime('%H', {_msk_dt_sql(col)}) as integer)"


def _msk_weekday_sql(col: str = "timestamp") -> str:
    return f"cast(strftime('%w', {_msk_dt_sql(col)}) as integer)"


def _msk_week_sql(col: str = "timestamp") -> str:
    return f"strftime('%Y-%W', {_msk_dt_sql(col)})"


def _now_msk_date_str() -> str:
    return _dt.datetime.now(MSK_TZ).strftime("%d.%m.%Y")


def _fmt_num(val: float | int) -> str:
    v = float(val)
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if abs(v) >= 10_000:
        return f"{v / 1_000:.1f}K"
    return f"{int(round(v)):,}".replace(",", " ")


def _clean_text_local(raw_content: Any) -> str:
    if not raw_content:
        return ""
    if isinstance(raw_content, dict):
        text = raw_content.get('text') or raw_content.get('caption') or ''
    else:
        try:
            content_dict = json.loads(raw_content)
            text = content_dict.get('text', '') or content_dict.get('caption', '') or ''
        except Exception:
            text = str(raw_content)
    if not text:
        return ""
    return _HTML_TAG_RE.sub(' ', text).strip()


# ---------------------------------------------------------------------------
# SSOT Privacy Context & Public Author Formatting
# ---------------------------------------------------------------------------
def generate_schizo_name(user_id: int) -> str:
    return generate_anon_name(user_id)


@dataclass
class StatsPrivacyContext:
    isolated_uids: frozenset[int] = field(default_factory=frozenset)
    has_is_isolated: bool = False
    has_is_shadow: bool = False
    has_timestamp_posts: bool = True
    anon_tag_stems: frozenset[str] = field(default_factory=frozenset)
    shadow_sql: str = ""
    human_sql: str = ""
    _isolated_sql_cache: str = ""

    def is_ai_or_system(self, uid: Any) -> bool:
        try:
            if uid is None:
                return True
            u = int(uid)
            return u <= 0 or u in AI_AUTHOR_IDS or is_mimicry_uid(u)
        except (TypeError, ValueError):
            return True

    def is_isolated(self, uid: Any) -> bool:
        try:
            return int(uid) in self.isolated_uids
        except (TypeError, ValueError):
            return False

    def is_public_human(self, uid: Any) -> bool:
        return (not self.is_ai_or_system(uid)) and (not self.is_isolated(uid))

    def public_human_sql(self, alias: str = "") -> str:
        """SQL predicate keeping only non-shadow, non-AI, non-mimic, non-isolated rows."""
        p = f"{alias}." if alias else ""
        clauses = [
            f"{p}author_id IS NOT NULL",
            f"{p}author_id > 0",
        ]
        ai_list = ",".join(str(x) for x in sorted(AI_AUTHOR_IDS) if x > 0)
        if ai_list:
            clauses.append(f"{p}author_id NOT IN ({ai_list})")
        clauses.append(f"NOT ({p}author_id BETWEEN 770100001 AND 770199999)")
        if self.has_is_shadow:
            clauses.append(f"COALESCE({p}is_shadow, 0) = 0")
        if self.has_is_isolated:
            clauses.append(
                f"{p}author_id NOT IN (SELECT DISTINCT user_id FROM Users WHERE COALESCE(is_isolated, 0) = 1)"
            )
        return " AND ".join(clauses)

    def non_shadow_sql(self, alias: str = "") -> str:
        p = f"{alias}." if alias else ""
        if self.has_is_shadow:
            return f"COALESCE({p}is_shadow, 0) = 0"
        return "1=1"

    def is_anon_tag_word(self, word_lower: str) -> bool:
        if not word_lower or not self.anon_tag_stems:
            return False
        if word_lower in self.anon_tag_stems:
            return True
        if len(word_lower) >= 6 and word_lower[:6] in self.anon_tag_stems:
            return True
        return False


def load_stats_privacy_context(conn: sqlite3.Connection) -> StatsPrivacyContext:
    """Loads global is_isolated set, schema flags, and anon-tag scrub stems once per run."""
    with contextlib.closing(conn.cursor()) as c:
        user_cols = _table_columns(c, "Users")
        post_cols = _table_columns(c, "Posts")
        has_iso = "is_isolated" in user_cols
        has_sh = "is_shadow" in post_cols

        isolated: set[int] = set()
        tag_stems: set[str] = set()

        if has_iso:
            try:
                c.execute("SELECT DISTINCT user_id FROM Users WHERE COALESCE(is_isolated, 0) = 1 AND user_id IS NOT NULL")
                for row in c.fetchall():
                    uid = row['user_id'] if isinstance(row, dict) else row[0]
                    if uid is not None:
                        isolated.add(int(uid))
            except Exception as exc:
                _CHART_LOGGER.warning("[Charts] Failed to load isolated users: %s", exc)

        # Build scrub set of phonetic anon tags (6-letter base stem) for isolated + recent active users
        # so Chart #15 / #16 never leak an isolated or real user's tag through replies/mentions.
        uids_to_scrub: set[int] = set(isolated)
        if _table_exists(c, "Posts"):
            try:
                since_90 = time.time() - 90 * 86400
                c.execute(
                    "SELECT DISTINCT author_id FROM Posts WHERE timestamp > ? AND author_id > 0 LIMIT 2000",
                    (since_90,),
                )
                for row in c.fetchall():
                    uid = row['author_id'] if isinstance(row, dict) else row[0]
                    if uid is not None:
                        uids_to_scrub.add(int(uid))
            except Exception:
                pass

        for uid in uids_to_scrub:
            try:
                ru = re.sub(r'\d+$', '', get_anon_id(uid, stream="ru")).lower()
                en = re.sub(r'\d+$', '', get_anon_id(uid, stream="en")).lower()
                if len(ru) >= 4:
                    tag_stems.add(ru)
                if len(en) >= 4:
                    tag_stems.add(en)
            except Exception:
                continue

        ctx = StatsPrivacyContext(
            isolated_uids=frozenset(isolated),
            has_is_isolated=has_iso,
            has_is_shadow=has_sh,
            anon_tag_stems=frozenset(tag_stems),
        )
        ctx.shadow_sql = ctx.non_shadow_sql()
        ctx.human_sql = ctx.public_human_sql()
        return ctx


def format_public_author(uid: Any, privacy: StatsPrivacyContext, *, compact: bool = False) -> str:
    """Single safe author formatter for public charts/reports. Never emits isolated/AI names."""
    if not privacy.is_public_human(uid):
        return "Скрытый" if compact else "Скрытый анон"
    u = int(uid)
    if compact:
        return get_anon_id(u, stream="ru")
    return generate_schizo_name(u)


# ---------------------------------------------------------------------------
# Single-Pass 30-Day Post Cache (eliminates 9x redundant full JSON scans)
# ---------------------------------------------------------------------------
@dataclass
class CachedPost:
    post_num: int
    board_id: str
    author_id: int
    reply_to: Optional[int]
    ts: float
    msk_date: str
    msk_hour: int
    msk_weekday: int  # 0=Sun..6=Sat (matches SQLite %w)
    content_type: str
    text: str
    is_public_human: bool
    is_ai: bool
    is_isolated: bool
    human_rx: list[str]
    mimic_rx: list[str]


def load_30d_posts_cache(
    c: sqlite3.Cursor,
    thirty_days_ago: float,
    privacy: StatsPrivacyContext,
) -> list[CachedPost]:
    sh_clause = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT post_num, board_id, author_id, reply_to_post_num, timestamp, content
        FROM Posts
        WHERE timestamp > ? AND {sh_clause}
    ''', (thirty_days_ago,))
    rows = c.fetchall()
    cached: list[CachedPost] = []
    for r in rows:
        ts_raw = r['timestamp']
        if ts_raw is None:
            continue
        ts = float(ts_raw)
        if ts < MIN_VALID_TS:
            continue
        dt_msk = _dt.datetime.fromtimestamp(ts, MSK_TZ)
        uid_raw = r['author_id']
        uid = int(uid_raw) if uid_raw is not None else 0
        is_iso = privacy.is_isolated(uid)
        is_ai = privacy.is_ai_or_system(uid)
        is_pub = (not is_iso) and (not is_ai)

        raw = r['content']
        ctype = 'text'
        text = ''
        human_rx: list[str] = []
        mimic_rx: list[str] = []
        if raw:
            try:
                d = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(d, dict):
                    t_raw = d.get('type', 'text') or 'text'
                    ctype = t_raw if t_raw in _MEDIA_LABELS else 'other'
                    raw_txt = d.get('text') or d.get('caption') or ''
                    if raw_txt:
                        text = _HTML_TAG_RE.sub(' ', str(raw_txt)).strip()
                    rx_users = (d.get('reactions') or {}).get('users') or {}
                    if isinstance(rx_users, dict):
                        for r_uid_s, emojis in rx_users.items():
                            if not emojis:
                                continue
                            try:
                                r_uid = int(r_uid_s)
                            except (TypeError, ValueError):
                                continue
                            if is_mimicry_uid(r_uid):
                                for em in emojis:
                                    ne = _normalize_emoji(em)
                                    if ne:
                                        mimic_rx.append(ne)
                            else:
                                for em in emojis:
                                    ne = _normalize_emoji(em)
                                    if ne:
                                        human_rx.append(ne)
                else:
                    text = _HTML_TAG_RE.sub(' ', str(d)).strip()
            except Exception:
                text = _HTML_TAG_RE.sub(' ', str(raw)).strip()

        cached.append(CachedPost(
            post_num=int(r['post_num'] or 0),
            board_id=str(r['board_id'] or 'b'),
            author_id=uid,
            reply_to=int(r['reply_to_post_num']) if r['reply_to_post_num'] is not None else None,
            ts=ts,
            msk_date=dt_msk.strftime('%Y-%m-%d'),
            msk_hour=dt_msk.hour,
            msk_weekday=(dt_msk.weekday() + 1) % 7,  # Python Mon=0..Sun=6 -> SQLite Sun=0..Sat=6
            content_type=ctype,
            text=text,
            is_public_human=is_pub,
            is_ai=is_ai,
            is_isolated=is_iso,
            human_rx=human_rx,
            mimic_rx=mimic_rx,
        ))
    return cached


def _is_noise_post(text: str) -> bool:
    if not text:
        return True
    if text.count('|') >= 3:
        return True
    if '[INFO]' in text or '[DEBUG]' in text or '[ERROR]' in text:
        return True
    if 'ChatGPT Cringe Report' in text or 'нелепых и шаблонных фразах' in text:
        return True
    return False


def _tokenize_clean_words(text: str, privacy: StatsPrivacyContext) -> list[str]:
    if _is_noise_post(text):
        return []
    out: list[str] = []
    for tok in _WORD_RE.findall(text.lower()):
        if tok in ALL_STOP_WORDS:
            continue
        if privacy.is_anon_tag_word(tok):
            continue
        out.append(tok)
    return out


# ---------------------------------------------------------------------------
# Theme, Chrome & Safe Figure Saving
# ---------------------------------------------------------------------------
def apply_dark_theme():
    """Applies unified dark neon rcParams before each render pass."""
    plt.style.use('dark_background')
    sns.set_theme(style="darkgrid", rc=SNS_THEME_RC)


apply_dark_theme()


def _make_fig(width_px: int = 1080, height_px: int = 720, **kwargs):
    fig = plt.figure(figsize=(width_px / 100.0, height_px / 100.0), facecolor=THEME_BG, **kwargs)
    return fig


def _style_header(
    fig,
    title: str,
    subtitle: str = "",
    *,
    accent: str = ACCENT_CYAN,
    footer_extra: str = "",
):
    """Consistent TG-mobile header, subtitle, and honest privacy footer."""
    fig.text(0.04, 0.962, title, fontsize=15.5, fontweight='bold', color=accent, ha='left', va='top')
    if subtitle:
        fig.text(0.04, 0.916, subtitle, fontsize=9.2, color=TEXT_MUTED, ha='left', va='top')
    # Subtle top accent bar
    bar_ax = fig.add_axes([0.04, 0.975, 0.92, 0.005])
    bar_ax.set_facecolor(accent)
    bar_ax.set_xticks([])
    bar_ax.set_yticks([])
    for sp in bar_ax.spines.values():
        sp.set_visible(False)

    footer = f"tgach.top  •  {_now_msk_date_str()} МСК  •  Без скрытых профилей и теней"
    if footer_extra:
        footer = f"{footer}  •  {footer_extra}"
    fig.text(0.5, 0.014, footer, fontsize=7.6, color=TEXT_DIM, ha='center', va='bottom')


def _style_ax(ax, *, grid_axis: str = 'y'):
    ax.set_facecolor(THEME_CARD)
    for sp in ('top', 'right'):
        ax.spines[sp].set_visible(False)
    for sp in ('left', 'bottom'):
        ax.spines[sp].set_color(THEME_BORDER)
    ax.tick_params(colors=TEXT_MUTED, labelsize=8.8)
    ax.grid(True, axis=grid_axis, color=THEME_GRID, linestyle='--', linewidth=0.7, alpha=0.65)
    ax.set_axisbelow(True)


def save_chart(images: list, filename: str, bbox_inches=None, fig=None):
    target_fig = fig if fig is not None else plt.gcf()
    buf = io.BytesIO()
    try:
        kwargs: dict[str, Any] = {
            "format": "png",
            "dpi": CHART_DPI,
            "facecolor": THEME_BG,
            "edgecolor": "none",
        }
        if bbox_inches:
            kwargs["bbox_inches"] = bbox_inches
            kwargs["pad_inches"] = 0.2
        target_fig.savefig(buf, **kwargs)
        buf.seek(0)
        images.append((filename, buf))
    finally:
        plt.close(target_fig)


def _compute_reply_edges(cached_posts: list[CachedPost], c: sqlite3.Cursor, thirty_days_ago: float, privacy: StatsPrivacyContext) -> list[dict[str, Any]]:
    """Builds public-human-only reply edges (replier -> original, weight) within 30d."""
    hp = privacy.human_sql
    c.execute(f'''
        SELECT repl.author_id as replier, orig.author_id as original, COUNT(*) as weight
        FROM Posts repl
        JOIN Posts orig ON repl.reply_to_post_num = orig.post_num AND repl.board_id = orig.board_id
        WHERE repl.timestamp > ? AND repl.timestamp >= ?
          AND {privacy.public_human_sql('repl')}
          AND {privacy.public_human_sql('orig')}
          AND repl.author_id != orig.author_id
        GROUP BY repl.author_id, orig.author_id
    ''', (thirty_days_ago, MIN_VALID_TS))
    rows = c.fetchall()
    return [r for r in rows if privacy.is_public_human(r['replier']) and privacy.is_public_human(r['original'])]


# ---------------------------------------------------------------------------
# Charts 1–10: Пульс и Активность
# ---------------------------------------------------------------------------
def _generate_chart_1(thirty_days_ago, c, images, privacy: StatsPrivacyContext):
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_date_sql()} as d, COUNT(*) as cnt
        FROM Posts
        WHERE timestamp > ? AND {sh}
        GROUP BY d ORDER BY d
    ''', (thirty_days_ago,))
    data = c.fetchall()
    if not data:
        return
    # Previous 30d delta
    c.execute(f'''
        SELECT COUNT(*) as n FROM Posts
        WHERE timestamp BETWEEN ? AND ? AND {sh}
    ''', (thirty_days_ago - 30 * 86400, thirty_days_ago))
    prev_total = (c.fetchone() or {}).get('n', 0) or 0

    df = pd.DataFrame(data)
    cur_total = int(df['cnt'].sum())
    delta_txt = f"Δ к пред. 30д: {((cur_total - prev_total) / prev_total) * 100:+.1f}%" if prev_total > 0 else f"Всего: {_fmt_num(cur_total)}"
    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.09, 0.14, 0.87, 0.71])
    _style_ax(ax)

    xs = np.arange(len(df))
    vals = df['cnt'].values.astype(float)
    roll7 = pd.Series(vals).rolling(7, min_periods=1).mean().values
    mean_v = float(vals.mean())

    ax.fill_between(xs, vals, color=ACCENT_ROSE, alpha=0.18, zorder=1)
    ax.plot(xs, vals, color=ACCENT_ROSE, linewidth=1.6, marker='o', markersize=4.5, label='Постов/день', zorder=2)
    ax.plot(xs, roll7, color=ACCENT_CYAN, linewidth=2.6, label='Тренд 7д', zorder=3)
    ax.axhline(mean_v, color=ACCENT_AMBER, linestyle='--', linewidth=1.2, alpha=0.8, label=f'Среднее: {mean_v:.0f}')

    idx_max = int(np.argmax(vals))
    ax.annotate(
        f'Пик: {int(vals[idx_max]):,}',
        xy=(idx_max, vals[idx_max]),
        xytext=(idx_max, vals[idx_max] * 1.11),
        arrowprops=dict(arrowstyle='->', color=ACCENT_MINT, lw=1.4),
        fontsize=8.8, fontweight='bold', color=ACCENT_MINT, ha='center',
    )

    step = max(1, len(df) // 8)
    ax.set_xticks(xs[::step])
    ax.set_xticklabels([d[5:] for d in df['d'].tolist()[::step]], rotation=25, ha='right')
    ax.set_ylim(0, max(vals.max() * 1.24, 10))
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _fmt_num(v)))
    ax.set_ylabel('Постов в сутки')
    ax.legend(loc='upper left', fontsize=8.8, framealpha=0.9)

    _style_header(
        fig,
        "1. Объем постов по дням (30д)",
        f"Всего: {cur_total:,} постов  •  Ср.: {mean_v:.0f}/день  •  {delta_txt}  •  МСК".replace(",", " "),
        accent=ACCENT_ROSE,
    )
    save_chart(images, '1_posts.png', fig=fig)


def _generate_chart_2(c, images, privacy: StatsPrivacyContext):
    hp = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_week_sql()} as week,
               COUNT(DISTINCT author_id) as cnt
        FROM Posts
        WHERE timestamp > ? AND author_id > 0 AND {hp}
        GROUP BY week ORDER BY week
    ''', (time.time() - 60 * 86400,))
    data = c.fetchall()
    if not data:
        return
    df = pd.DataFrame(data)
    weeks = df['week'].tolist()
    counts = [int(v) for v in df['cnt'].tolist()]
    xs = np.arange(len(weeks))
    max_c = max(counts) or 1

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.09, 0.14, 0.87, 0.71])
    _style_ax(ax)

    colors = [plt.colormaps['GnBu'](0.38 + 0.56 * v / max_c) for v in counts]
    ax.bar(xs, counts, color=colors, edgecolor=THEME_BG, linewidth=0.9, width=0.68, zorder=2)
    roll3 = pd.Series(counts).rolling(3, min_periods=1).mean().tolist()
    ax.plot(xs, roll3, color=ACCENT_AMBER, linewidth=2.6, marker='o', markersize=4.5, label='Тренд 3 нед', zorder=3)

    for x, v in zip(xs, counts):
        ax.text(x, v + max_c * 0.02, str(v), ha='center', va='bottom', fontsize=9, fontweight='bold', color=TEXT_MAIN)

    ax.set_xticks(xs)
    ax.set_xticklabels([w.replace('20', '') for w in weeks], rotation=28, ha='right')
    ax.set_ylim(0, max_c * 1.24)
    ax.set_ylabel('Уникальных авторов в неделю')
    ax.legend(loc='upper left', fontsize=8.8)

    avg_c = sum(counts) / max(len(counts), 1)
    _style_header(
        fig,
        "2. Активные авторы по неделям (60д)",
        f"Среднее: {avg_c:.0f}/нед  •  Пик: {max(counts)}  •  Мин: {min(counts)}  •  Без ботов",
        accent=ACCENT_BLUE,
    )
    save_chart(images, '2_wau.png', fig=fig)


def _generate_chart_3(cached_posts: list[CachedPost], images):
    daily: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for p in cached_posts:
        if not p.is_public_human:
            continue
        daily[p.msk_date][0] += 1
        if p.text and _SWEAR_RE.search(p.text.lower()):
            daily[p.msk_date][1] += 1
    if not daily:
        return
    rows = [{'d': d, 'pct': 100.0 * t / max(tot, 1)} for d, (tot, t) in sorted(daily.items())]
    df = pd.DataFrame(rows)
    xs = np.arange(len(df))
    vals = df['pct'].values
    roll7 = pd.Series(vals).rolling(7, min_periods=1).mean().values
    avg_v = float(vals.mean())

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.09, 0.14, 0.87, 0.71])
    _style_ax(ax)

    ax.fill_between(xs, vals, color=ACCENT_ROSE, alpha=0.16, zorder=1)
    ax.plot(xs, vals, color=ACCENT_ROSE, linewidth=1.6, marker='o', markersize=4, label='Дневной %', zorder=2)
    ax.plot(xs, roll7, color=ACCENT_AMBER, linewidth=2.6, label='Тренд 7д', zorder=3)
    ax.axhline(avg_v, color=TEXT_MUTED, linestyle='--', linewidth=1.1, label=f'Среднее: {avg_v:.1f}%')

    idx_max = int(np.argmax(vals))
    ax.annotate(
        f'Пик: {vals[idx_max]:.1f}%',
        xy=(idx_max, vals[idx_max]),
        xytext=(idx_max, vals[idx_max] + max(vals.max() * 0.12, 2.0)),
        arrowprops=dict(arrowstyle='->', color=ACCENT_ROSE, lw=1.4),
        fontsize=8.8, color=ACCENT_ROSE, ha='center', fontweight='bold',
    )

    step = max(1, len(df) // 8)
    ax.set_xticks(xs[::step])
    ax.set_xticklabels([d[5:] for d in df['d'].tolist()[::step]], rotation=25, ha='right')
    ax.set_ylim(0, max(vals.max() * 1.28, 15.0))
    ax.set_ylabel('% постов с матом')
    ax.legend(loc='upper left', fontsize=8.8)

    _style_header(
        fig,
        "3. Доля мата по дням (30д)",
        f"Публичные авторы  •  Среднее: {avg_v:.1f}%  •  Макс: {vals.max():.1f}%",
        accent=ACCENT_ROSE,
    )
    save_chart(images, '3_toxicity.png', fig=fig)


def _generate_chart_4(thirty_days_ago, c, images, privacy: StatsPrivacyContext):
    hp = privacy.human_sql
    c.execute(f'''
        SELECT author_id, COUNT(*) as cnt
        FROM Posts
        WHERE timestamp > ? AND {hp}
        GROUP BY author_id ORDER BY cnt DESC LIMIT 10
    ''', (thirty_days_ago,))
    data = c.fetchall()
    if not data:
        return
    df = pd.DataFrame(data)
    df['author_name'] = df['author_id'].apply(lambda u: format_public_author(u, privacy))
    df = df.iloc[::-1].reset_index(drop=True)
    max_v = int(df['cnt'].max()) or 1

    fig = _make_fig(1080, 760)
    ax = fig.add_axes([0.24, 0.12, 0.70, 0.74])
    _style_ax(ax, grid_axis='x')

    colors = [plt.colormaps['magma'](0.38 + 0.52 * v / max_v) for v in df['cnt']]
    bars = ax.barh(df['author_name'], df['cnt'], color=colors, edgecolor=THEME_BG, height=0.68)
    for bar, v in zip(bars, df['cnt']):
        ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                f"{int(v):,}".replace(",", " "), va='center', ha='left', fontsize=9.5, fontweight='bold', color=TEXT_MAIN)

    ax.set_xlim(0, max_v * 1.18)
    ax.set_xlabel('Постов за 30 дней')
    _style_header(
        fig,
        "4. Топ-10 самых активных анонов (30д)",
        f"Сумма топ-10: {int(df['cnt'].sum()):,} постов  •  Только публичные живые авторы".replace(",", " "),
        accent=ACCENT_AMBER,
    )
    save_chart(images, '4_top_schizos.png', fig=fig)


def _generate_chart_5(thirty_days_ago, c, images, privacy: StatsPrivacyContext):
    c.execute(f'''
        SELECT orig.author_id, COUNT(*) as cnt
        FROM Posts repl
        JOIN Posts orig ON repl.reply_to_post_num = orig.post_num AND repl.board_id = orig.board_id
        WHERE repl.timestamp > ?
          AND {privacy.public_human_sql('orig')}
          AND {privacy.non_shadow_sql('repl')}
          AND repl.author_id != orig.author_id
        GROUP BY orig.author_id ORDER BY cnt DESC LIMIT 15
    ''', (thirty_days_ago,))
    data = c.fetchall()
    if not data:
        return
    df = pd.DataFrame(data)
    df['author_name'] = df['author_id'].apply(lambda u: format_public_author(u, privacy))
    df = df.iloc[::-1].reset_index(drop=True)
    max_v = int(df['cnt'].max()) or 1

    fig = _make_fig(1080, 900)
    ax = fig.add_axes([0.24, 0.10, 0.70, 0.78])
    _style_ax(ax, grid_axis='x')

    colors = [plt.colormaps['cool'](0.18 + 0.75 * v / max_v) for v in df['cnt']]
    bars = ax.barh(df['author_name'], df['cnt'], color=colors, edgecolor=THEME_BG, height=0.68)
    for bar, v in zip(bars, df['cnt']):
        ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                f"{int(v):,}".replace(",", " "), va='center', ha='left', fontsize=9.2, fontweight='bold', color=TEXT_MAIN)

    ax.set_xlim(0, max_v * 1.18)
    ax.set_xlabel('Входящих ответов получено')
    _style_header(
        fig,
        "5. Топ-15 главных байтеров (30д)",
        "Кому чаще всего отвечают другие аноны  •  Самоответы исключены",
        accent=ACCENT_CYAN,
    )
    save_chart(images, '5_provocateurs.png', fig=fig)


def _generate_chart_6(cached_posts: list[CachedPost], images):
    lengths = [len(p.text) for p in cached_posts if p.text]
    if not lengths:
        return
    arr = np.array(lengths)
    arr_clip = arr[arr < 600]
    if len(arr_clip) == 0:
        arr_clip = arr

    one_w = sum(1 for p in cached_posts if p.text and len(p.text.split()) <= 3)
    short_c = sum(1 for p in cached_posts if p.text and len(p.text.split()) > 3 and len(p.text) <= 100)
    mid_c = sum(1 for p in cached_posts if p.text and 100 < len(p.text) <= 400)
    long_c = sum(1 for p in cached_posts if p.text and len(p.text) > 400)
    tot = max(one_w + short_c + mid_c + long_c, 1)

    fig = _make_fig(1080, 760)
    gs = fig.add_gridspec(2, 1, height_ratios=[2.1, 1.0], left=0.09, right=0.95, top=0.84, bottom=0.11, hspace=0.38)
    ax = fig.add_subplot(gs[0])
    _style_ax(ax)

    _, bins, patches = ax.hist(arr_clip, bins=45, edgecolor=THEME_BG, linewidth=0.45, zorder=2)
    for patch, left in zip(patches, bins[:-1]):
        if left < 25:
            patch.set_facecolor(ACCENT_ROSE)
        elif left < 150:
            patch.set_facecolor(ACCENT_VIOLET)
        else:
            patch.set_facecolor(ACCENT_MINT)

    p50 = float(np.percentile(arr, 50))
    p90 = float(np.percentile(arr, 90))
    for pv, lbl, col in ((p50, f'Медиана {p50:.0f}', ACCENT_AMBER), (p90, f'P90 {p90:.0f}', ACCENT_CYAN)):
        if pv < 600:
            ax.axvline(pv, color=col, linestyle='--', linewidth=1.6, zorder=3)
            ax.text(pv + 6, ax.get_ylim()[1] * 0.90, lbl, color=col, fontsize=8.8, fontweight='bold', va='top')

    ax.set_xlabel('Длина текста (символы, срез до 600)')
    ax.set_ylabel('Постов')
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _fmt_num(v)))

    # Bottom profile strip (replaces old Chart #20 чтиво!)
    ax2 = fig.add_subplot(gs[1])
    _style_ax(ax2, grid_axis='x')
    cats = ['1–3 слова', 'Короткие\n(<100 симв.)', 'Обсуждения\n(100–400)', 'Лонгриды\n(>400)']
    pcts = [100 * one_w / tot, 100 * short_c / tot, 100 * mid_c / tot, 100 * long_c / tot]
    cols = [ACCENT_ROSE, ACCENT_AMBER, ACCENT_BLUE, ACCENT_MINT]
    bars = ax2.barh(cats[::-1], pcts[::-1], color=cols[::-1], edgecolor=THEME_BG, height=0.62)
    for bar, pct in zip(bars, pcts[::-1]):
        ax2.text(bar.get_width() + 1.0, bar.get_y() + bar.get_height() / 2, f"{pct:.1f}%", va='center', fontsize=9, fontweight='bold', color=TEXT_MAIN)
    ax2.set_xlim(0, max(max(pcts) * 1.22, 20))
    ax2.set_xlabel('Доля от текстовых постов (%)')

    _style_header(
        fig,
        "6. Длина постов и профиль чтива (30д)",
        f"Текстовых: {len(arr):,}  •  Медиана: {p50:.0f} симв.  •  Среднее: {arr.mean():.0f} симв.".replace(",", " "),
        accent=ACCENT_VIOLET,
    )
    save_chart(images, '6_post_length.png', fig=fig)


def _generate_chart_7(cached_posts: list[CachedPost], images, privacy: StatsPrivacyContext):
    night_p = sum(1 for p in cached_posts if 1 <= p.msk_hour < 6)
    day_p = len(cached_posts) - night_p
    if night_p + day_p == 0:
        return

    owl_counts: Counter[int] = Counter()
    for p in cached_posts:
        if p.is_public_human and 1 <= p.msk_hour < 6:
            owl_counts[p.author_id] += 1
    top_owls = owl_counts.most_common(5)

    fig = _make_fig(1080, 720)
    gs = fig.add_gridspec(1, 2, width_ratios=[1.0, 1.35], left=0.05, right=0.95, top=0.82, bottom=0.14, wspace=0.35)
    ax_pie = fig.add_subplot(gs[0])
    ax_pie.set_facecolor(THEME_BG)
    ax_pie.pie(
        [night_p, day_p],
        labels=['Ночь\n01–06 МСК', 'День/вечер\n06–01 МСК'],
        autopct='%1.1f%%',
        startangle=130,
        colors=[ACCENT_VIOLET, ACCENT_AMBER],
        wedgeprops=dict(width=0.48, edgecolor=THEME_BG, linewidth=2.2),
        textprops=dict(color=TEXT_MAIN, fontsize=9.5, fontweight='bold'),
        pctdistance=0.75,
    )

    ax_bar = fig.add_subplot(gs[1])
    _style_ax(ax_bar, grid_axis='x')
    if top_owls:
        names = [format_public_author(u, privacy, compact=True) for u, _ in reversed(top_owls)]
        vals = [cnt for _, cnt in reversed(top_owls)]
        bars = ax_bar.barh(names, vals, color=ACCENT_VIOLET, edgecolor=THEME_BG, height=0.62)
        max_v = max(vals) or 1
        for bar, v in zip(bars, vals):
            ax_bar.text(bar.get_width() + max_v * 0.02, bar.get_y() + bar.get_height() / 2,
                        f"{v:,}".replace(",", " "), va='center', fontsize=9.5, fontweight='bold', color=TEXT_MAIN)
        ax_bar.set_xlim(0, max_v * 1.24)
        ax_bar.set_title('Топ-5 ночных сов (публичные)', fontsize=11, fontweight='bold', color=TEXT_MAIN, pad=10)
        ax_bar.set_xlabel('Постов в 01:00–06:00 МСК')
    else:
        ax_bar.text(0.5, 0.5, 'Нет ночных постов', ha='center', va='center', color=TEXT_MUTED)
        ax_bar.set_xticks([])
        ax_bar.set_yticks([])

    _style_header(
        fig,
        "7. Клуб полуночников 01–06 МСК (30д)",
        f"Ночных: {night_p:,} ({100 * night_p / max(night_p + day_p, 1):.1f}%)  •  Дневных: {day_p:,}".replace(",", " "),
        accent=ACCENT_VIOLET,
    )
    save_chart(images, '7_night_owls.png', fig=fig)


def _generate_chart_8(cached_posts: list[CachedPost], images):
    if not cached_posts:
        return
    counts: Counter[str] = Counter(p.content_type for p in cached_posts)
    text_total = counts.get('text', 0)
    media_total = sum(v for k, v in counts.items() if k != 'text')
    if text_total + media_total == 0:
        return

    fig = _make_fig(1080, 760)
    gs = fig.add_gridspec(1, 2, width_ratios=[1.0, 1.45], left=0.04, right=0.95, top=0.82, bottom=0.12, wspace=0.42)
    ax_pie = fig.add_subplot(gs[0])
    ax_pie.set_facecolor(THEME_BG)
    ax_pie.pie(
        [text_total, media_total],
        labels=['Чистый\nтекст', 'Медиа\nи голос'],
        autopct='%1.1f%%',
        startangle=120,
        colors=[ACCENT_BLUE, ACCENT_ROSE],
        wedgeprops=dict(width=0.48, edgecolor=THEME_BG, linewidth=2.2),
        textprops=dict(color=TEXT_MAIN, fontsize=9.5, fontweight='bold'),
        pctdistance=0.75,
    )

    items = sorted(((k, v) for k, v in counts.items() if v > 0), key=lambda kv: kv[1])
    lbls = [_MEDIA_LABELS.get(k, k) for k, _ in items]
    vals = [v for _, v in items]
    tot = sum(vals) or 1
    max_v = max(vals) or 1

    ax_bar = fig.add_subplot(gs[1])
    _style_ax(ax_bar, grid_axis='x')
    colors = [PALETTE_MULTI[i % len(PALETTE_MULTI)] for i in range(len(items))]
    bars = ax_bar.barh(lbls, vals, color=colors, edgecolor=THEME_BG, height=0.66)
    for bar, v in zip(bars, vals):
        ax_bar.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                    f"{v:,} ({100 * v / tot:.1f}%)".replace(",", " "), va='center', fontsize=8.4, color=TEXT_MAIN, fontweight='bold')
    ax_bar.set_xlim(0, max_v * 1.38)
    ax_bar.set_xlabel('Постов за 30 дней')
    ax_bar.set_title('Все типы контента', fontsize=11, fontweight='bold', color=TEXT_MAIN, pad=10)

    _style_header(
        fig,
        "8. Форматы контента: все 10 типов (30д)",
        f"Всего: {tot:,}  •  Фото: {counts['photo']:,}  •  Видео: {counts['video']:,}  •  Голос: {counts['voice']:,}  •  Альбомы: {counts['media_group']:,}".replace(",", " "),
        accent=ACCENT_ROSE,
    )
    save_chart(images, '8_media_breakdown.png', fig=fig)


def _generate_chart_9(thirty_days_ago, c, images, privacy: StatsPrivacyContext):
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT
            SUM(CASE WHEN reply_to_post_num IS NOT NULL THEN 1 ELSE 0 END) as replies,
            SUM(CASE WHEN reply_to_post_num IS NULL THEN 1 ELSE 0 END) as singles
        FROM Posts WHERE timestamp > ? AND {sh}
    ''', (thirty_days_ago,))
    r9 = c.fetchone()
    if not r9:
        return
    replies_cnt = int(r9['replies'] or 0)
    singles_cnt = int(r9['singles'] or 0)
    if replies_cnt + singles_cnt == 0:
        return

    c.execute(f'''
        SELECT (repl.timestamp - orig.timestamp) as delta_sec
        FROM Posts repl
        JOIN Posts orig ON repl.reply_to_post_num = orig.post_num AND repl.board_id = orig.board_id
        WHERE repl.timestamp > ? AND repl.timestamp >= orig.timestamp
          AND {privacy.non_shadow_sql('repl')} AND {privacy.non_shadow_sql('orig')}
    ''', (thirty_days_ago,))
    deltas = [float(row['delta_sec']) for row in c.fetchall() if row['delta_sec'] is not None]

    fig = _make_fig(1080, 720)
    gs = fig.add_gridspec(1, 2, width_ratios=[1.0, 1.45], left=0.05, right=0.95, top=0.82, bottom=0.14, wspace=0.45)
    ax_pie = fig.add_subplot(gs[0])
    ax_pie.set_facecolor(THEME_BG)
    ax_pie.pie(
        [replies_cnt, singles_cnt],
        labels=['Диалоги\n(с ответом)', 'Одиночные\nпосты'],
        autopct='%1.1f%%',
        startangle=135,
        colors=[ACCENT_MINT, TEXT_DIM],
        wedgeprops=dict(width=0.48, edgecolor=THEME_BG, linewidth=2.2),
        textprops=dict(color=TEXT_MAIN, fontsize=9.5, fontweight='bold'),
        pctdistance=0.75,
    )

    ax_bar = fig.add_subplot(gs[1])
    _style_ax(ax_bar, grid_axis='x')
    med_txt = ""
    if deltas:
        d_arr = np.array(deltas)
        med_min = float(np.median(d_arr)) / 60.0
        med_txt = f"  •  Медиана ответа: {med_min:.1f} мин"
        b_vals = [
            int((d_arr <= 120).sum()),
            int(((d_arr > 120) & (d_arr <= 900)).sum()),
            int(((d_arr > 900) & (d_arr <= 3600)).sum()),
            int(((d_arr > 3600) & (d_arr <= 21600)).sum()),
            int((d_arr > 21600).sum()),
        ][::-1]
        b_lbls = ['< 2 мин', '2–15 мин', '15–60 мин', '1–6 часов', '> 6 часов'][::-1]
        colors = [ACCENT_ROSE, ACCENT_AMBER, ACCENT_BLUE, ACCENT_CYAN, ACCENT_MINT]
        bars = ax_bar.barh(b_lbls, b_vals, color=colors, edgecolor=THEME_BG, height=0.64)
        max_dv = max(b_vals) or 1
        tot_d = sum(b_vals) or 1
        for bar, v in zip(bars, b_vals):
            ax_bar.text(bar.get_width() + max_dv * 0.02, bar.get_y() + bar.get_height() / 2,
                        f"{v:,} ({100 * v / tot_d:.1f}%)".replace(",", " "), va='center', fontsize=8.8, color=TEXT_MAIN, fontweight='bold')
        ax_bar.set_xlim(0, max_dv * 1.40)
        ax_bar.set_title('Скорость ответа на пост', fontsize=11, fontweight='bold', color=TEXT_MAIN, pad=10)
        ax_bar.set_xlabel('Количество ответов')

    _style_header(
        fig,
        "9. Диалоги и скорость ответов (30д)",
        f"Диалоги: {100 * replies_cnt / max(replies_cnt + singles_cnt, 1):.1f}%{med_txt}",
        accent=ACCENT_MINT,
    )
    save_chart(images, '9_dialogue_level.png', fig=fig)


def _generate_chart_10(thirty_days_ago, c, images, privacy: StatsPrivacyContext):
    """Merged 30d Heatmap 7x24 with Δ trend arrows vs previous 30d (MSK)."""
    sh = privacy.non_shadow_sql()

    def _grid(t_start: float, t_end: Optional[float] = None) -> np.ndarray:
        if t_end is not None:
            c.execute(f'''
                SELECT {_msk_weekday_sql()} as w, {_msk_hour_sql()} as h, COUNT(*) as cnt
                FROM Posts WHERE timestamp BETWEEN ? AND ? AND {sh}
                GROUP BY w, h
            ''', (t_start, t_end))
        else:
            c.execute(f'''
                SELECT {_msk_weekday_sql()} as w, {_msk_hour_sql()} as h, COUNT(*) as cnt
                FROM Posts WHERE timestamp > ? AND {sh}
                GROUP BY w, h
            ''', (t_start,))
        g = np.zeros((7, 24))
        for r in c.fetchall():
            g[int(r['w'])][int(r['h'])] = r['cnt']
        return g

    cur_raw = _grid(thirty_days_ago)
    prev_raw = _grid(thirty_days_ago - 30 * 86400, thirty_days_ago)
    if cur_raw.sum() == 0:
        return
    # Reorder Mon..Sun (SQLite: 1..6,0)
    order = [1, 2, 3, 4, 5, 6, 0]
    days_ru = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
    cur = cur_raw[order]
    prev = prev_raw[order]
    trend = np.sign(cur - prev)

    vmax = float(np.percentile(cur[cur > 0], 95)) if (cur > 0).any() else 1.0
    fig = _make_fig(1080, 580)
    ax = fig.add_axes([0.07, 0.14, 0.90, 0.70])
    ax.set_facecolor(THEME_BG)
    ax.grid(False)

    im = ax.imshow(cur, cmap=HEAT_MINT, aspect='auto', vmin=0, vmax=max(vmax, 1.0), interpolation='nearest')
    for d in range(7):
        for h in range(24):
            val = int(cur[d][h])
            tr = trend[d][h]
            if val > 0:
                tc = '#0b0f17' if val > vmax * 0.65 else TEXT_MAIN
                ax.text(h, d - 0.10, str(val), ha='center', va='center', fontsize=6.1, color=tc, fontweight='bold')
            if tr > 0:
                ax.text(h, d + 0.28, '▲', ha='center', va='center', fontsize=5.8, color='#86efac' if val <= vmax * 0.65 else '#064e3b')
            elif tr < 0:
                ax.text(h, d + 0.28, '▼', ha='center', va='center', fontsize=5.8, color='#fb7185')

    ax.set_xticks(range(24))
    ax.set_xticklabels([f'{h:02d}' for h in range(24)], fontsize=8)
    ax.set_yticks(range(7))
    ax.set_yticklabels(days_ru, fontsize=9.5, fontweight='bold')
    ax.set_xlabel('Час суток (МСК)')
    for sp in ax.spines.values():
        sp.set_color(THEME_BORDER)

    peak_d, peak_h = np.unravel_index(int(np.argmax(cur)), cur.shape)
    _style_header(
        fig,
        "10. Тепловая карта 7×24 с трендом (30д, МСК)",
        f"Пик: {days_ru[peak_d]} {peak_h:02d}:00 МСК ({int(cur[peak_d, peak_h])} пст)  •  ▲ рост / ▼ спад к прошлым 30д",
        accent=ACCENT_MINT,
    )
    save_chart(images, '10_heatmap.png', fig=fig)


# ---------------------------------------------------------------------------
# Charts 11–20: Социология, Тексты и Богатство
# ---------------------------------------------------------------------------
def _generate_chart_11(edges_data, images, privacy: StatsPrivacyContext):
    try:
        if not edges_data:
            return
        import networkx as nx
        G = nx.Graph()
        for edge in edges_data:
            u, v, w = int(edge['replier']), int(edge['original']), int(edge['weight'])
            if u == v or not privacy.is_public_human(u) or not privacy.is_public_human(v):
                continue
            if G.has_edge(u, v):
                G[u][v]['weight'] += w
            else:
                G.add_edge(u, v, weight=w)
        if len(G) == 0:
            return

        top_nodes = [n for n, _ in sorted(G.degree(weight='weight'), key=lambda x: x[1], reverse=True)[:42]]
        G_sub = G.subgraph(top_nodes).copy()
        G_sub.remove_edges_from([(u, v) for u, v, d in G_sub.edges(data=True) if d['weight'] < 2])
        if len(G_sub) == 0:
            return
        try:
            communities = sorted(nx.community.louvain_communities(G_sub, seed=42), key=len, reverse=True)
        except Exception:
            communities = [set(G_sub.nodes())]

        pos: dict[int, tuple[float, float]] = {}
        num_comm = len(communities)
        for i, comm in enumerate(communities):
            angle = 2 * math.pi * i / max(1, num_comm)
            radius = 1.9 if num_comm > 1 else 0.0
            cx, cy = radius * math.cos(angle), radius * math.sin(angle)
            if len(comm) > 1:
                sp = nx.spring_layout(G_sub.subgraph(comm), k=0.65 / math.sqrt(len(comm)), iterations=70, seed=42 + i)
                for node, (nx_x, nx_y) in sp.items():
                    pos[node] = (cx + nx_x * 0.92, cy + nx_y * 0.92)
            else:
                pos[next(iter(comm))] = (cx, cy)

        fig = _make_fig(1080, 900)
        ax = fig.add_axes([0.04, 0.07, 0.92, 0.79])
        ax.set_facecolor(THEME_BG)

        for i, comm in enumerate(communities):
            if len(comm) >= 3:
                pts = np.array([pos[n] for n in comm])
                ctr = pts.mean(axis=0)
                col = PALETTE_MULTI[i % len(PALETTE_MULTI)]
                md = max(float(np.linalg.norm(pt - ctr)) for pt in pts) + 0.35
                ax.add_patch(plt.Circle(ctr, md, color=col, alpha=0.05, zorder=1))

        for u, v, d in G_sub.edges(data=True):
            p1, p2 = pos[u], pos[v]
            w = d['weight']
            uc = next((i for i, cm in enumerate(communities) if u in cm), 0)
            vc = next((i for i, cm in enumerate(communities) if v in cm), 0)
            if uc == vc:
                col = PALETTE_MULTI[uc % len(PALETTE_MULTI)]
                alpha = min(0.65, 0.22 + 0.08 * math.log(w + 1))
                lw = min(3.4, 0.8 + 0.5 * math.log(w + 1))
            else:
                col, alpha, lw = TEXT_DIM, 0.14, 0.55
            ax.plot([p1[0], p2[0]], [p1[1], p2[1]], color=col, alpha=alpha, linewidth=lw, zorder=2)

        for i, comm in enumerate(communities):
            col = PALETTE_MULTI[i % len(PALETTE_MULTI)]
            cn = list(comm)
            pts = [pos[n] for n in cn]
            sizes = [max(110, min(720, G_sub.degree(n, weight='weight') * 16)) for n in cn]
            ax.scatter([p[0] for p in pts], [p[1] for p in pts], s=[s * 1.45 for s in sizes], color=col, alpha=0.14, zorder=3)
            ax.scatter([p[0] for p in pts], [p[1] for p in pts], s=sizes, color=col, alpha=0.92, edgecolor='#ffffff', linewidths=1.0, zorder=4)

        for idx, comm in enumerate(communities[:8]):
            leader = max(comm, key=lambda n: G_sub.degree(n, weight='weight'))
            px, py = pos[leader]
            lbl = format_public_author(leader, privacy, compact=True)
            txt = ax.text(px, py + 0.17, f"Лидер: {lbl}", fontsize=8.8, fontweight='bold', color='#ffffff', ha='center', va='bottom', zorder=6)
            txt.set_bbox(dict(facecolor=THEME_CARD, edgecolor=PALETTE_MULTI[idx % len(PALETTE_MULTI)], boxstyle='round,pad=0.3', alpha=0.95, linewidth=1.1))

        ax.axis('off')
        _style_header(
            fig,
            "11. Граф социальных пузырей (30д)",
            f"Кластеров: {len(communities)}  •  Узлов: {len(G_sub)}  •  Сильных связей: {G_sub.number_of_edges()}  •  Только публичные люди",
            accent=ACCENT_CYAN,
        )
        save_chart(images, '11_echo_chambers.png', fig=fig)
    except Exception as exc:
        _CHART_LOGGER.warning("Error Chart 11: %s", exc)


def _generate_chart_12(edges_data, images, privacy: StatsPrivacyContext):
    try:
        if not edges_data:
            return
        import networkx as nx
        DiG = nx.DiGraph()
        for edge in edges_data:
            u, v, w = int(edge['replier']), int(edge['original']), int(edge['weight'])
            if u == v or not privacy.is_public_human(u) or not privacy.is_public_human(v):
                continue
            DiG.add_edge(u, v, weight=w)
        if len(DiG) == 0:
            return
        pr = sorted(nx.pagerank(DiG, weight='weight').items(), key=lambda x: x[1], reverse=True)[:10]
        df_pr = pd.DataFrame(pr, columns=['author_id', 'pagerank'])
        df_pr['author_name'] = df_pr['author_id'].apply(lambda u: format_public_author(u, privacy))
        df_pr = df_pr.iloc[::-1].reset_index(drop=True)
        max_v = float(df_pr['pagerank'].max()) or 1.0

        fig = _make_fig(1080, 720)
        ax = fig.add_axes([0.24, 0.13, 0.70, 0.73])
        _style_ax(ax, grid_axis='x')
        colors = [plt.colormaps['cool'](0.25 + 0.7 * v / max_v) for v in df_pr['pagerank']]
        bars = ax.barh(df_pr['author_name'], df_pr['pagerank'], color=colors, edgecolor=THEME_BG, height=0.66)
        for bar, v in zip(bars, df_pr['pagerank']):
            ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                    f"{v:.4f}", va='center', fontsize=9.2, fontweight='bold', color=TEXT_MAIN)
        ax.set_xlim(0, max_v * 1.2)
        ax.set_xlabel('Индекс влияния (вес входящих ответов)')
        _style_header(
            fig,
            "12. Топ-10 центров внимания (30д)",
            "Кто собирает максимум осмысленных ответов в сети  •  Без ботов и скрытых",
            accent=ACCENT_VIOLET,
        )
        save_chart(images, '12_pagerank.png', fig=fig)
    except Exception as exc:
        _CHART_LOGGER.warning("Error Chart 12: %s", exc)


def _generate_chart_13(edges_data, images, privacy: StatsPrivacyContext):
    try:
        if not edges_data:
            return
        mutuals: dict[tuple[int, int], dict[int, int]] = {}
        for edge in edges_data:
            u, v, w = int(edge['replier']), int(edge['original']), int(edge['weight'])
            if u == v or not privacy.is_public_human(u) or not privacy.is_public_human(v):
                continue
            pair = (u, v) if u < v else (v, u)
            mutuals.setdefault(pair, {pair[0]: 0, pair[1]: 0})
            mutuals[pair][u] += w
        mlist = []
        for (u, v), ws in mutuals.items():
            rec = 2 * min(ws.get(u, 0), ws.get(v, 0))
            if rec > 0:
                mlist.append((u, v, rec))
        if not mlist:
            return
        top10 = sorted(mlist, key=lambda x: x[2], reverse=True)[:10]
        rows = [
            {'pair': f"{format_public_author(u, privacy, compact=True)} ↔ {format_public_author(v, privacy, compact=True)}", 'score': rec}
            for u, v, rec in reversed(top10)
        ]
        df_m = pd.DataFrame(rows)
        max_v = int(df_m['score'].max()) or 1

        fig = _make_fig(1080, 760)
        ax = fig.add_axes([0.28, 0.12, 0.66, 0.74])
        _style_ax(ax, grid_axis='x')
        colors = [plt.colormaps['spring'](0.25 + 0.65 * v / max_v) for v in df_m['score']]
        bars = ax.barh(df_m['pair'], df_m['score'], color=colors, edgecolor=THEME_BG, height=0.66)
        for bar, v in zip(bars, df_m['score']):
            ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                    f"{int(v):,}".replace(",", " "), va='center', fontsize=9.2, fontweight='bold', color=TEXT_MAIN)
        ax.set_xlim(0, max_v * 1.18)
        ax.set_xlabel('Взаимных ответов (2 × min(A→B, B→A))')
        _style_header(
            fig,
            "13. Топ-10 взаимных дуэтов (30д)",
            "Самые плотные двусторонние переписки  •  Только публичные авторы",
            accent=ACCENT_MINT,
        )
        save_chart(images, '13_circlejerk.png', fig=fig)
    except Exception as exc:
        _CHART_LOGGER.warning("Error Chart 13: %s", exc)


def _generate_chart_14(cached_posts: list[CachedPost], images):
    user_ts: dict[int, list[float]] = defaultdict(list)
    for p in cached_posts:
        if p.is_public_human:
            user_ts[p.author_id].append(p.ts)
    if not user_ts:
        return
    durations: list[float] = []
    for times in user_ts.values():
        times.sort()
        start_ts = prev_ts = times[0]
        for ts in times[1:]:
            if ts - prev_ts > 900:
                durations.append(max((prev_ts - start_ts) / 60.0, 1.0))
                start_ts = ts
            prev_ts = ts
        durations.append(max((prev_ts - start_ts) / 60.0, 1.0))
    arr_all = np.array(durations)
    flash_cnt = int((arr_all <= 1.0).sum())
    arr = arr_all[(arr_all > 1.0) & (arr_all < 180.0)]
    if len(arr) == 0:
        arr = arr_all[arr_all < 180.0]
    if len(arr) == 0:
        return

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.09, 0.14, 0.87, 0.71])
    _style_ax(ax)

    _, bins, patches = ax.hist(arr, bins=36, edgecolor=THEME_BG, linewidth=0.45, zorder=2)
    for patch, left in zip(patches, bins[:-1]):
        if left < 5:
            patch.set_facecolor(ACCENT_BLUE)
        elif left < 30:
            patch.set_facecolor(ACCENT_AMBER)
        else:
            patch.set_facecolor(ACCENT_ROSE)

    p50 = float(np.percentile(arr, 50))
    p90 = float(np.percentile(arr, 90))
    for pv, lbl, col in ((p50, f'Медиана {p50:.0f}м', ACCENT_CYAN), (p90, f'P90 {p90:.0f}м', ACCENT_MINT)):
        ax.axvline(pv, color=col, linestyle='--', linewidth=1.6, zorder=3)
        ax.text(pv + 2.0, ax.get_ylim()[1] * 0.88, lbl, color=col, fontsize=8.8, fontweight='bold', va='top')

    ax.set_xlabel('Длительность сессии (минуты, пауза >15 мин = новая сессия)')
    ax.set_ylabel('Количество сессий')
    _style_header(
        fig,
        "14. Длина непрерывного залипания (30д)",
        f"Сессий: {len(arr_all):,}  •  Быстрых (≤1м): {flash_cnt:,}  •  Длиннее 30м: {100 * (arr > 30).mean():.1f}%".replace(",", " "),
        accent=ACCENT_AMBER,
    )
    save_chart(images, '14_sessions.png', fig=fig)


def _generate_chart_15(cached_posts: list[CachedPost], images, privacy: StatsPrivacyContext):
    """Mem-Radar with Laplace smoothing (no fake +4000%), RU+EN stopwords, anon-tag scrub, xlim padding."""
    now_ts = time.time()
    t7 = now_ts - 7 * 86400
    t14 = now_ts - 14 * 86400
    c1: Counter[str] = Counter()
    c2: Counter[str] = Counter()
    for p in cached_posts:
        if not p.is_public_human:
            continue
        if p.ts > t7:
            c1.update(_tokenize_clean_words(p.text, privacy))
        elif p.ts > t14:
            c2.update(_tokenize_clean_words(p.text, privacy))
    if not c1:
        return

    rising = []
    for word, n1 in c1.items():
        n2 = c2.get(word, 0)
        if n1 >= 6 and n1 > n2:
            # Laplace-smoothed growth ratio avoids dividing by 0
            ratio_pct = ((n1 + 1.0) / (n2 + 1.0) - 1.0) * 100.0
            rising.append({'word': word, 'n1': n1, 'n2': n2, 'pct': ratio_pct})
    if not rising:
        return
    top15 = sorted(rising, key=lambda x: (x['pct'], x['n1']), reverse=True)[:15]
    df = pd.DataFrame(top15).iloc[::-1].reset_index(drop=True)
    max_v = float(df['pct'].max()) or 1.0

    fig = _make_fig(1080, 860)
    ax = fig.add_axes([0.21, 0.11, 0.72, 0.75])
    _style_ax(ax, grid_axis='x')
    colors = [plt.colormaps['inferno'](0.42 + 0.48 * v / max_v) for v in df['pct']]
    bars = ax.barh(df['word'], df['pct'], color=colors, edgecolor=THEME_BG, height=0.66)
    for bar, row in zip(bars, df.itertuples()):
        ax.text(
            bar.get_width() + max_v * 0.015,
            bar.get_y() + bar.get_height() / 2,
            f"+{int(round(row.pct))}%  ({row.n2}→{row.n1})",
            va='center', ha='left', fontsize=8.8, fontweight='bold', color=TEXT_MAIN,
        )
    ax.set_xlim(0, max_v * 1.36)
    ax.set_xlabel('Сглаженный прирост частоты к пред. неделе (%)')
    _style_header(
        fig,
        "15. Мем-радар: взлетающие слова (7д vs пред. 7д)",
        "Слова от 6 упоминаний  •  Без тегов анонов, HTML и служебного шума",
        accent=ACCENT_AMBER,
    )
    save_chart(images, '15_meme_radar.png', fig=fig)


def _generate_chart_16(cached_posts: list[CachedPost], images, privacy: StatsPrivacyContext):
    counter: Counter[str] = Counter()
    for p in cached_posts:
        if p.is_public_human:
            counter.update(_tokenize_clean_words(p.text, privacy))
    top_w = counter.most_common(25)
    if not top_w:
        return
    df = pd.DataFrame(top_w, columns=['word', 'cnt']).iloc[::-1].reset_index(drop=True)
    max_v = int(df['cnt'].max()) or 1

    fig = _make_fig(1080, 960)
    ax = fig.add_axes([0.21, 0.08, 0.72, 0.80])
    _style_ax(ax, grid_axis='x')
    colors = [plt.colormaps['plasma'](0.22 + 0.68 * v / max_v) for v in df['cnt']]
    bars = ax.barh(df['word'], df['cnt'], color=colors, edgecolor=THEME_BG, height=0.68)
    for bar, v in zip(bars, df['cnt']):
        ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                f"{int(v):,}".replace(",", " "), va='center', fontsize=8.8, fontweight='bold', color=TEXT_MAIN)
    ax.set_xlim(0, max_v * 1.18)
    ax.set_xlabel('Упоминаний за 30 дней')
    _style_header(
        fig,
        "16. Частотный словарь: топ-25 слов (30д)",
        "Только публичные авторы  •  Без тегов анонов, ИИ и HTML-мусора",
        accent=ACCENT_ROSE,
    )
    save_chart(images, '16_top_words.png', fig=fig)


def _generate_chart_17(cached_posts: list[CachedPost], images):
    """Fast precompiled regex sentiment index (База vs Сажа, ~0.3s instead of 9.2s)."""
    daily: dict[str, list[float]] = defaultdict(list)
    pos_tot = 0
    neg_tot = 0
    for p in cached_posts:
        if not p.is_public_human or not p.text:
            continue
        low = p.text.lower()
        pc = len(_POS_WORD_RE.findall(low))
        nc = len(_NEG_WORD_RE.findall(low))
        pos_tot += pc
        neg_tot += nc
        daily[p.msk_date].append(float(pc - nc))
    if not daily:
        return
    rows = [{'d': d, 'sentiment': float(np.mean(vs))} for d, vs in sorted(daily.items())]
    df = pd.DataFrame(rows)
    df['ema'] = df['sentiment'].ewm(span=3, adjust=False).mean()
    xs = np.arange(len(df))
    vals = df['sentiment'].values
    tot_m = max(pos_tot + neg_tot, 1)

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.09, 0.14, 0.87, 0.71])
    _style_ax(ax)

    ax.fill_between(xs, 0, np.maximum(vals, 0), color=ACCENT_MINT, alpha=0.32, label='Зона Базы (+)')
    ax.fill_between(xs, 0, np.minimum(vals, 0), color=ACCENT_ROSE, alpha=0.32, label='Зона Сажи (−)')
    ax.plot(xs, vals, color=TEXT_MUTED, alpha=0.55, linewidth=1.2, marker='o', markersize=3.5)
    ax.plot(xs, df['ema'].values, color=ACCENT_CYAN, linewidth=2.5, label='Тренд (EMA-3)')
    ax.axhline(0, color=TEXT_MAIN, linewidth=1.0, linestyle='--', alpha=0.6)

    step = max(1, len(df) // 8)
    ax.set_xticks(xs[::step])
    ax.set_xticklabels([d[5:] for d in df['d'].tolist()[::step]], rotation=25, ha='right')
    ax.set_ylabel('Средний балл на пост')
    ax.legend(loc='upper left', fontsize=8.6)

    _style_header(
        fig,
        "17. Индекс Базы и Сажи по тексту (30д)",
        f"База: {100 * pos_tot / tot_m:.1f}%  •  Сажа: {100 * neg_tot / tot_m:.1f}%  •  Маркеров: {tot_m:,}".replace(",", " "),
        accent=ACCENT_ROSE,
    )
    save_chart(images, '17_sentiment.png', fig=fig)


def _generate_chart_18(cached_posts: list[CachedPost], images, privacy: StatsPrivacyContext):
    user_texts: dict[int, list[str]] = defaultdict(list)
    for p in cached_posts:
        if p.is_public_human and p.text:
            user_texts[p.author_id].append(p.text.lower())
    if not user_texts:
        return
    top_users = sorted(user_texts.items(), key=lambda x: len(x[1]), reverse=True)[:10]
    results = []
    for uid, texts in top_users:
        words = [w.strip('.,!?-()":;«»—') for w in " ".join(texts).split() if w.strip('.,!?-()":;«»—')]
        segs = [words[i:i + 100] for i in range(0, len(words), 100) if len(words[i:i + 100]) == 100]
        if segs:
            score = sum(len(set(s)) / 100.0 for s in segs) / len(segs)
        else:
            score = len(set(words)) / len(words) if words else 0.0
        results.append((uid, score))
    df = pd.DataFrame(results, columns=['author_id', 'score']).sort_values('score', ascending=True).reset_index(drop=True)
    df['name'] = df['author_id'].apply(lambda u: format_public_author(u, privacy))
    max_v = float(df['score'].max()) or 1.0

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.24, 0.13, 0.70, 0.73])
    _style_ax(ax, grid_axis='x')
    colors = [plt.colormaps['viridis'](0.3 + 0.65 * v / max_v) for v in df['score']]
    bars = ax.barh(df['name'], df['score'], color=colors, edgecolor=THEME_BG, height=0.66)
    for bar, v in zip(bars, df['score']):
        ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                f"{v:.3f}", va='center', fontsize=9.2, fontweight='bold', color=TEXT_MAIN)
    ax.set_xlim(0, max_v * 1.18)
    ax.set_xlabel('Доля уникальных слов на каждые 100 слов (выше = богаче речь)')
    _style_header(
        fig,
        "18. Богатство словаря топ-10 авторов (30д)",
        "Сравнение разнообразия речи среди самых активных публичных анонов",
        accent=ACCENT_AMBER,
    )
    save_chart(images, '18_lexical_diversity.png', fig=fig)


def _generate_chart_19(thirty_days_ago, c, images, privacy: StatsPrivacyContext):
    """Shows non-/b/ ecosystem clearly while reporting /b/ share in the KPI subtitle."""
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT board_id, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND {sh}
        GROUP BY board_id ORDER BY cnt DESC
    ''', (thirty_days_ago,))
    rows = c.fetchall()
    if not rows:
        return
    total = sum(int(r['cnt']) for r in rows) or 1
    b_cnt = sum(int(r['cnt']) for r in rows if r['board_id'] == 'b')
    non_b = [r for r in rows if r['board_id'] != 'b']
    display_rows = non_b[:10] if non_b else rows[:10]
    labels = [f"/{r['board_id']}/" for r in reversed(display_rows)]
    vals = [int(r['cnt']) for r in reversed(display_rows)]
    max_v = max(vals) or 1

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.16, 0.13, 0.77, 0.73])
    _style_ax(ax, grid_axis='x')
    colors = [PALETTE_MULTI[i % len(PALETTE_MULTI)] for i in range(len(vals))]
    bars = ax.barh(labels, vals, color=colors, edgecolor=THEME_BG, height=0.66)
    for bar, v in zip(bars, vals):
        ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                f"{v:,} ({100 * v / total:.2f}%)".replace(",", " "), va='center', fontsize=9, fontweight='bold', color=TEXT_MAIN)
    ax.set_xlim(0, max_v * 1.28)
    ax.set_xlabel('Постов за 30 дней')

    subtitle = f"Активных досок: {len(rows)}  •  Доля /b/: {100 * b_cnt / total:.1f}% ({b_cnt:,} пст)  •  Вне /b/: {total - b_cnt:,}".replace(",", " ")
    _style_header(fig, "19. Экосистема разделов вне /b/ (30д)", subtitle, accent=ACCENT_CYAN)
    save_chart(images, '19_boards.png', fig=fig)


def _generate_chart_20(c, images, privacy: StatsPrivacyContext):
    """REAL Wealth Lorenz Curve & Gini Index (₪), public human balances only."""
    if not _table_exists(c, "Users"):
        return
    u_cols = _table_columns(c, "Users")
    if "balance" not in u_cols:
        return
    iso_cond = "AND COALESCE(is_isolated, 0) = 0" if privacy.has_is_isolated else ""
    ai_list = ",".join(str(x) for x in sorted(AI_AUTHOR_IDS) if x > 0)
    ai_cond = f"AND user_id NOT IN ({ai_list})" if ai_list else ""
    c.execute(f'''
        SELECT user_id, SUM(COALESCE(balance, 0)) as bal
        FROM Users
        WHERE user_id > 0 AND NOT (user_id BETWEEN 770100001 AND 770199999) {ai_cond} {iso_cond}
        GROUP BY user_id
        HAVING bal >= 0
        ORDER BY bal ASC
    ''')
    bals = np.array([float(r['bal']) for r in c.fetchall()], dtype=float)
    pos_bals = bals[bals > 0]
    if len(pos_bals) < 2 or pos_bals.sum() <= 0:
        return

    n = len(pos_bals)
    cum_w = np.concatenate([[0.0], np.cumsum(pos_bals) / pos_bals.sum()])
    cum_p = np.linspace(0.0, 1.0, n + 1)
    # Gini via trapezoidal integral
    area = float(np.trapezoid(cum_w, cum_p)) if hasattr(np, "trapezoid") else float(np.trapz(cum_w, cum_p))
    gini = max(0.0, min(1.0, 1.0 - 2.0 * area))
    top1_cnt = max(1, int(math.ceil(n * 0.01)))
    top10_cnt = max(1, int(math.ceil(n * 0.10)))
    top1_share = 100.0 * pos_bals[-top1_cnt:].sum() / pos_bals.sum()
    top10_share = 100.0 * pos_bals[-top10_cnt:].sum() / pos_bals.sum()
    median_b = float(np.median(pos_bals))
    avg_b = float(pos_bals.mean())

    fig = _make_fig(1080, 760)
    ax = fig.add_axes([0.10, 0.13, 0.85, 0.72])
    _style_ax(ax, grid_axis='both')
    ax.plot([0, 100], [0, 100], color=TEXT_DIM, linestyle='--', linewidth=1.4, label='Абсолютное равенство')
    ax.fill_between(cum_p * 100, cum_w * 100, cum_p * 100, color=ACCENT_ROSE, alpha=0.22, label=f'Неравенство (Джини = {gini:.3f})')
    ax.plot(cum_p * 100, cum_w * 100, color=ACCENT_AMBER, linewidth=2.6, label='Кривая Лоренца (₪)')

    # Mark 90th percentile
    idx90 = int(round(0.90 * n))
    y90 = float(cum_w[idx90] * 100)
    ax.scatter([90], [y90], color=ACCENT_CYAN, s=55, zorder=5, edgecolor='#ffffff', linewidth=1.2)
    ax.annotate(
        f'Топ-10% держат\n{top10_share:.1f}% всех ₪',
        xy=(90, y90), xytext=(55, max(y90 + 20, 48)),
        arrowprops=dict(arrowstyle='->', color=ACCENT_CYAN, lw=1.4),
        fontsize=9.2, fontweight='bold', color=ACCENT_CYAN,
        bbox=dict(facecolor=THEME_CARD, edgecolor=ACCENT_CYAN, boxstyle='round,pad=0.35'),
    )

    kpi_txt = (
        f"Кошельков > 0: {n:,}\n"
        f"Всего ₪: {_fmt_num(pos_bals.sum())}\n"
        f"Топ-1%: {top1_share:.1f}%\n"
        f"Медиана: {_fmt_num(median_b)} ₪\n"
        f"Среднее: {_fmt_num(avg_b)} ₪"
    ).replace(",", " ")
    ax.text(
        0.04, 0.94, kpi_txt, transform=ax.transAxes,
        va='top', ha='left', fontsize=9, fontweight='bold', color=TEXT_MAIN,
        bbox=dict(facecolor=THEME_BG, edgecolor=THEME_BORDER, boxstyle='round,pad=0.45', alpha=0.92),
    )

    ax.set_xlim(0, 100)
    ax.set_ylim(0, 100)
    ax.set_xlabel('Доля самых бедных анонов (%)')
    ax.set_ylabel('Доля совокупного капитала (%)')
    ax.legend(loc='lower right', fontsize=8.8)

    _style_header(
        fig,
        "20. Неравенство богатства: Лоренц и Джини (₪)",
        f"Индекс Джини: {gini:.3f}  •  Топ-10%: {top10_share:.1f}%  •  Публичные кошельки (скрытые исключены)",
        accent=ACCENT_AMBER,
    )
    save_chart(images, '20_lorenz.png', fig=fig)


# ---------------------------------------------------------------------------
# Charts 21–30: Ритмы, Реакции и Экономика Абу
# ---------------------------------------------------------------------------
def _generate_chart_21(c, images, privacy: StatsPrivacyContext):
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_weekday_sql()} as w, {_msk_hour_sql()} as h, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND {sh}
        GROUP BY w, h
    ''', (time.time() - 90 * 86400,))
    data = c.fetchall()
    if not data:
        return
    grid = np.zeros((7, 24))
    for r in data:
        grid[int(r['w'])][int(r['h'])] = r['cnt']
    order = [1, 2, 3, 4, 5, 6, 0]
    days_ru = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
    grid = grid[order]

    fig = _make_fig(1080, 560)
    ax = fig.add_axes([0.07, 0.14, 0.80, 0.70])
    ax.grid(False)
    im = ax.imshow(grid, cmap=HEAT_HEAT, aspect='auto', interpolation='nearest')
    ax.set_xticks(range(24))
    ax.set_xticklabels([f'{h:02d}' for h in range(24)], fontsize=8)
    ax.set_yticks(range(7))
    ax.set_yticklabels(days_ru, fontsize=9.5, fontweight='bold')
    ax.set_xlabel('Час суток (МСК)')
    cax = fig.add_axes([0.89, 0.14, 0.02, 0.70])
    cb = fig.colorbar(im, cax=cax)
    cb.ax.tick_params(colors=TEXT_MUTED, labelsize=8)
    cb.set_label('постов', color=TEXT_MUTED, fontsize=8.5)
    _style_header(
        fig,
        "21. Долгий ритм: 7×24 за 90 дней (МСК)",
        f"Всего учтено: {int(grid.sum()):,} постов за квартал".replace(",", " "),
        accent=ACCENT_AMBER,
    )
    save_chart(images, '21_heatmap_90.png', fig=fig)


def _generate_chart_22(c, images, privacy: StatsPrivacyContext):
    try:
        from scipy.interpolate import make_interp_spline
        sh = privacy.non_shadow_sql()
        c.execute(f'''
            SELECT {_msk_weekday_sql()} as w, {_msk_hour_sql()} as h, COUNT(*) as cnt
            FROM Posts WHERE timestamp > ? AND {sh}
            GROUP BY w, h
        ''', (time.time() - 90 * 86400,))
        data = c.fetchall()
        if not data:
            return
        dh = defaultdict(lambda: np.zeros(24))
        for r in data:
            dh[int(r['w'])][int(r['h'])] = r['cnt']
        day_indices = [1, 2, 3, 4, 5, 6, 0]
        days_ru = ['ПН', 'ВТ', 'СР', 'ЧТ', 'ПТ', 'СБ', 'ВС']
        hrs = np.arange(24)
        x_smooth = np.linspace(0, 23, 120)
        gmax = max(float(dh[d].max()) for d in day_indices) or 1.0

        fig = _make_fig(1080, 820)
        gs = fig.add_gridspec(7, 1, hspace=0.18, left=0.10, right=0.86, top=0.85, bottom=0.10)
        axes = []
        for idx, d_idx in enumerate(day_indices):
            ax = fig.add_subplot(gs[idx, 0])
            axes.append(ax)
            ax.set_facecolor(THEME_BG)
            raw_y = dh[d_idx]
            peak_h = int(np.argmax(raw_y))
            peak_v = raw_y[peak_h]
            spl = make_interp_spline(hrs, raw_y, k=3)
            y_sm = np.clip(spl(x_smooth), 0, None)
            col = PALETTE_MULTI[idx % len(PALETTE_MULTI)]
            ax.fill_between(x_smooth, 0, y_sm, color=col, alpha=0.35)
            ax.plot(x_smooth, y_sm, color=col, linewidth=2.0)
            ax.scatter([peak_h], [peak_v], color='#ffffff', s=28, edgecolors=col, linewidths=1.8, zorder=5)
            ax.text(peak_h, peak_v + gmax * 0.08, f"{peak_h:02d}:00", fontsize=7.6, fontweight='bold', color=TEXT_MAIN, ha='center')
            ax.text(-0.02, 0.45, days_ru[idx], transform=ax.transAxes, fontsize=10, fontweight='bold', color=col, ha='right', va='center')
            ax.text(1.02, 0.45, _fmt_num(raw_y.sum()), transform=ax.transAxes, fontsize=8.5, fontweight='bold', color=TEXT_MUTED, ha='left', va='center')
            ax.set_xlim(-0.5, 23.5)
            ax.set_ylim(0, gmax * 1.42)
            ax.set_xticks([])
            ax.set_yticks([])
            for sp in ax.spines.values():
                sp.set_visible(False)
            ax.grid(axis='x', color=THEME_GRID, linestyle='--', alpha=0.4)
        axes[-1].set_xticks(hrs[::2])
        axes[-1].set_xticklabels([f'{h:02d}:00' for h in hrs[::2]], fontsize=8, color=TEXT_MUTED)
        axes[-1].set_xlabel('Час суток (МСК)', fontsize=9, color=TEXT_MUTED)
        _style_header(
            fig,
            "22. Суточный профиль по дням недели (90д, МСК)",
            "Белая точка — пиковый час дня  •  Справа — всего постов",
            accent=ACCENT_BLUE,
        )
        save_chart(images, '22_ridge_weekday.png', fig=fig)
    except Exception as exc:
        _CHART_LOGGER.warning("Error Chart 22: %s", exc)


def _generate_chart_23(c, images, privacy: StatsPrivacyContext):
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_hour_sql()} as h, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND {sh}
        GROUP BY h ORDER BY h
    ''', (time.time() - 90 * 86400,))
    data = c.fetchall()
    if not data:
        return
    hd = {int(r['h']): int(r['cnt']) for r in data}
    vals = np.array([hd.get(h, 0) for h in range(24)], dtype=float)
    vals_n = vals / (vals.max() or 1.0)
    peak_hr = int(np.argmax(vals))
    quiet_hr = int(np.argmin(vals))

    fig = _make_fig(960, 960)
    ax = fig.add_subplot(111, polar=True)
    fig.subplots_adjust(left=0.08, right=0.92, top=0.82, bottom=0.08)
    ax.set_facecolor(THEME_CARD)
    theta = np.linspace(0, 2 * np.pi, 24, endpoint=False) - np.pi / 2
    width = 2 * np.pi / 24 * 0.80
    colors = [HEAT_MINT(0.25 + 0.72 * v) for v in vals_n]
    colors[peak_hr] = ACCENT_CYAN
    colors[quiet_hr] = ACCENT_ROSE
    ax.bar(theta, vals_n, width=width, bottom=0.18, color=colors, edgecolor=THEME_BG, linewidth=0.9)
    for i in range(24):
        ax.text(theta[i], 1.29, f'{i:02d}', ha='center', va='center', fontsize=9, color=TEXT_MAIN, fontweight='bold' if i % 6 == 0 else 'normal')
    ax.text(0, 0, _fmt_num(vals.sum()), ha='center', va='center', fontsize=17, fontweight='bold', color=TEXT_MAIN)
    ax.set_ylim(0, 1.44)
    ax.set_xticks([])
    ax.set_yticks([])
    ax.spines['polar'].set_visible(False)
    ax.grid(False)
    _style_header(
        fig,
        "23. Часовой циферблат активности (90д, МСК)",
        f"Пик: {peak_hr:02d}:00 (бирюза)  •  Тишина: {quiet_hr:02d}:00 (красный)",
        accent=ACCENT_CYAN,
    )
    save_chart(images, '23_activity_clock.png', fig=fig)


def _generate_chart_24(c, images, privacy: StatsPrivacyContext):
    """26-week calendar wrapped into 2 stacked 13-week strips -> ar=1.93, mobile-readable!"""
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_date_sql()} as day, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND {sh}
        GROUP BY day ORDER BY day
    ''', (time.time() - 186 * 86400,))
    data = c.fetchall()
    if not data:
        return
    day_map = {r['day']: int(r['cnt']) for r in data}
    end_dt = _dt.datetime.now(MSK_TZ).date()
    end_sun = end_dt + _dt.timedelta(days=6 - end_dt.weekday())
    start_mon = end_sun - _dt.timedelta(days=26 * 7 - 1)
    vmax = float(np.percentile(list(day_map.values()), 95)) if day_map else 1.0

    fig = _make_fig(1080, 560)
    days_ru = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
    im_last = None
    for row_idx in range(2):
        ax = fig.add_axes([0.07, 0.49 - row_idx * 0.34, 0.83, 0.27])
        ax.grid(False)
        cal = np.zeros((7, 13))
        block_start = start_mon + _dt.timedelta(days=row_idx * 13 * 7)
        cur = block_start
        for w in range(13):
            for d in range(7):
                cal[d, w] = day_map.get(cur.isoformat(), 0)
                cur += _dt.timedelta(days=1)
        im_last = ax.imshow(cal, cmap=HEAT_MINT, aspect='auto', vmin=0, vmax=max(vmax, 1.0), interpolation='nearest')
        ax.set_yticks(range(7))
        ax.set_yticklabels(days_ru, fontsize=7.5)
        w_ticks = [0, 3, 6, 9, 12]
        ax.set_xticks(w_ticks)
        ax.set_xticklabels([(block_start + _dt.timedelta(days=w * 7)).strftime('%d.%m') for w in w_ticks], fontsize=7.8)
        for sp in ax.spines.values():
            sp.set_color(THEME_BORDER)
        ax.set_title(
            f"{block_start.strftime('%d.%m.%Y')} — {(block_start + _dt.timedelta(days=90)).strftime('%d.%m.%Y')}",
            fontsize=8.8, color=TEXT_MUTED, loc='left', pad=4,
        )

    if im_last is not None:
        cax = fig.add_axes([0.915, 0.15, 0.016, 0.61])
        cb = fig.colorbar(im_last, cax=cax)
        cb.ax.tick_params(colors=TEXT_MUTED, labelsize=7.5)
    _style_header(
        fig,
        "24. Календарь активности (26 нед, МСК)",
        f"Макс. за день: {max(day_map.values()):,}  •  Дней с активностью: {len(day_map)}".replace(",", " "),
        accent=ACCENT_MINT,
    )
    save_chart(images, '24_calendar_180.png', fig=fig)


def _generate_chart_25(c, images, privacy: StatsPrivacyContext):
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_date_sql()} as d, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND {sh}
        GROUP BY d ORDER BY d
    ''', (MIN_VALID_TS,))
    data = c.fetchall()
    if not data:
        return
    df = pd.DataFrame(data)
    df['cumsum'] = df['cnt'].cumsum()
    xs = np.arange(len(df))
    tot = int(df['cumsum'].iloc[-1])

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.10, 0.14, 0.85, 0.71])
    _style_ax(ax)
    ax.fill_between(xs, df['cumsum'], color=ACCENT_BLUE, alpha=0.22)
    ax.plot(xs, df['cumsum'], color=ACCENT_BLUE, linewidth=2.6)
    ax.scatter([xs[-1]], [tot], color=ACCENT_CYAN, s=50, zorder=5, edgecolor='#ffffff', linewidth=1.2)
    ax.annotate(_fmt_num(tot), xy=(xs[-1], tot), xytext=(xs[-1], tot * 0.90),
                ha='right', fontsize=10, fontweight='bold', color=ACCENT_CYAN)

    step = max(1, len(df) // 8)
    ax.set_xticks(xs[::step])
    ax.set_xticklabels([df['d'].iloc[i] for i in range(0, len(df), step)], rotation=25, ha='right', fontsize=8.2)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _fmt_num(v)))
    ax.set_ylabel('Накопленных постов')
    _style_header(
        fig,
        "25. Кумулятивный рост архива постов",
        f"Всего: {tot:,} постов  •  С {df['d'].iloc[0]} по {df['d'].iloc[-1]}  •  Аномалия 1970 исключена".replace(",", " "),
        accent=ACCENT_BLUE,
    )
    save_chart(images, '25_cumulative.png', fig=fig)


def _generate_chart_26(cached_posts: list[CachedPost], images):
    """True reply-chain depth computed via parent map scoped by (board_id, post_num)."""
    if not cached_posts:
        return
    parent_map: dict[tuple[str, int], Optional[tuple[str, int]]] = {}
    for p in cached_posts:
        key = (p.board_id, p.post_num)
        parent_map[key] = (p.board_id, p.reply_to) if p.reply_to is not None else None

    depth_cache: dict[tuple[str, int], int] = {}

    def _depth(node: tuple[str, int]) -> int:
        if node in depth_cache:
            return depth_cache[node]
        seen: set[tuple[str, int]] = set()
        cur = node
        steps = 0
        while cur in parent_map and parent_map[cur] is not None and cur not in seen and steps < 25:
            seen.add(cur)
            nxt = parent_map[cur]
            if nxt in depth_cache:
                steps += 1 + depth_cache[nxt]
                break
            cur = nxt
            steps += 1
        depth_cache[node] = steps
        return steps

    buckets = {0: 0, 1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    max_depth = 0
    for key in parent_map:
        d = _depth(key)
        if d > max_depth:
            max_depth = d
        buckets[min(d, 5)] += 1

    labels = ['0 (корн.)', 'Ур. 1', 'Ур. 2', 'Ур. 3', 'Ур. 4', '5+']
    vals = [buckets[k] for k in range(6)]
    max_v = max(vals) or 1

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.10, 0.14, 0.85, 0.71])
    _style_ax(ax)
    colors = [TEXT_DIM, ACCENT_BLUE, ACCENT_CYAN, ACCENT_VIOLET, ACCENT_AMBER, ACCENT_ROSE]
    bars = ax.bar(labels, vals, color=colors, edgecolor=THEME_BG, linewidth=1.0, width=0.66)
    tot = max(sum(vals), 1)
    for bar, v in zip(bars, vals):
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + max_v * 0.018,
                f"{_fmt_num(v)}\n({100 * v / tot:.1f}%)", ha='center', va='bottom', fontsize=8.5, fontweight='bold', color=TEXT_MAIN)
    ax.set_ylim(0, max_v * 1.24)
    ax.set_ylabel('Количество постов')
    ax.set_xlabel('Глубина цепочки ответов в дереве')
    _style_header(
        fig,
        "26. Глубина веток дискуссии (30д)",
        f"Макс. цепочка: {max_depth} шагов  •  Глубина 3+: {sum(vals[3:]):,} постов".replace(",", " "),
        accent=ACCENT_VIOLET,
    )
    save_chart(images, '26_reply_depth.png', fig=fig)


def _generate_chart_27(c, images, privacy: StatsPrivacyContext):
    """Health Radar normalized against 90-day rolling monthly pace (no stale /500.0 cap)."""
    sh = privacy.non_shadow_sql()
    now = time.time()
    t7, t30, t90 = now - 7 * 86400, now - 30 * 86400, now - 90 * 86400
    c.execute(f'SELECT COUNT(*) as n FROM Posts WHERE timestamp > ? AND {sh}', (t30,))
    posts30 = int((c.fetchone() or {}).get('n', 0) or 0)
    c.execute(f'SELECT COUNT(*) as n FROM Posts WHERE timestamp > ? AND {sh}', (t7,))
    posts7 = int((c.fetchone() or {}).get('n', 0) or 0)
    c.execute(f'SELECT COUNT(*) as n FROM Posts WHERE timestamp > ? AND {sh}', (t90,))
    posts90_avg30 = max(float((c.fetchone() or {}).get('n', 0) or 0) / 3.0, 1.0)
    c.execute(f'SELECT COUNT(DISTINCT author_id) as n FROM Posts WHERE timestamp > ? AND author_id > 0 AND {sh}', (t30,))
    uniq30 = int((c.fetchone() or {}).get('n', 0) or 0)
    c.execute(f'SELECT COUNT(DISTINCT author_id) as n FROM Posts WHERE timestamp > ? AND author_id > 0 AND {sh}', (t90,))
    uniq90_target = max(float((c.fetchone() or {}).get('n', 0) or 0) * 0.55, 10.0)
    c.execute(f'SELECT COUNT(*) as n FROM Posts WHERE reply_to_post_num IS NOT NULL AND timestamp > ? AND {sh}', (t30,))
    replies30 = int((c.fetchone() or {}).get('n', 0) or 0)
    c.execute(f'SELECT COUNT(DISTINCT author_id) as n FROM Posts WHERE timestamp > ? AND author_id > 0 AND {sh}', (t7,))
    wau = int((c.fetchone() or {}).get('n', 0) or 0)
    c.execute(f'SELECT COUNT(*) as n FROM Posts WHERE timestamp > ? AND content LIKE \'%"reactions"%\' AND {sh}', (t30,))
    rx_posts = int((c.fetchone() or {}).get('n', 0) or 0)

    categories = ['Объем\n(к ср. 90д)', 'Темп 7д\n(к 30д)', 'Авторы\n(30д)', 'Диалог\n(%)', 'Реакции\n(%)', 'Онлайн\nWAU/MAU']
    ref_vals = [
        min(posts30 / posts90_avg30, 1.0),
        min((posts7 * 4.285) / max(posts30, 1), 1.0),
        min(uniq30 / uniq90_target, 1.0),
        min((replies30 / max(posts30, 1)) / 0.55, 1.0),
        min((rx_posts / max(posts30, 1)) / 0.30, 1.0),
        min((wau / max(uniq30, 1)) / 0.55, 1.0),
    ]
    N = len(categories)
    angles = [n / float(N) * 2 * math.pi for n in range(N)] + [0.0]
    vals_r = ref_vals + [ref_vals[0]]
    score = 100.0 * sum(ref_vals) / N
    score_col = ACCENT_MINT if score >= 68 else ACCENT_AMBER if score >= 42 else ACCENT_ROSE

    fig = _make_fig(960, 960)
    ax = fig.add_subplot(111, polar=True)
    fig.subplots_adjust(left=0.14, right=0.86, top=0.79, bottom=0.14)
    ax.set_facecolor(THEME_CARD)
    ax.fill(angles, vals_r, color=score_col, alpha=0.24)
    ax.plot(angles, vals_r, color=score_col, linewidth=2.6)
    for ang, val in zip(angles[:-1], ref_vals):
        ax.plot(ang, val, 'o', color=score_col, markersize=7.5, zorder=5)
        lr = val + 0.11 if val < 0.80 else val - 0.14
        ax.text(ang, max(0.10, lr), f'{val * 100:.0f}%', ha='center', va='center', fontsize=8.8, color=TEXT_MAIN, fontweight='bold')
    ax.set_xticks(angles[:-1])
    ax.set_xticklabels(categories, fontsize=9.8, color=TEXT_MAIN, fontweight='bold')
    ax.tick_params(pad=14)
    ax.set_ylim(0, 1.0)
    ax.set_yticks([0.25, 0.5, 0.75, 1.0])
    ax.set_yticklabels(['25%', '50%', '75%', '100%'], fontsize=7.5, color=TEXT_DIM)
    ax.grid(color=THEME_BORDER, linewidth=0.9, linestyle='--')
    ax.spines['polar'].set_color(THEME_BORDER)

    fig.text(0.5, 0.065, f"Индекс здоровья: {score:.0f} / 100", ha='center', va='center', fontsize=14, fontweight='bold', color=score_col)
    _style_header(
        fig,
        "27. Радар здоровья борды (30д)",
        f"Нормализовано к собственному ритму 90д  •  MAU: {uniq30}  •  WAU: {wau}",
        accent=score_col,
    )
    save_chart(images, '27_radar.png', fig=fig)


def _generate_chart_28(cached_posts: list[CachedPost], images):
    """NEW Killer Chart: Reaction War — Base vs Saja & REAL Human vs Mimic split."""
    human_cnt: Counter[str] = Counter()
    mimic_cnt: Counter[str] = Counter()
    daily_human: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [pos, neg]
    for p in cached_posts:
        for em in p.human_rx:
            human_cnt[em] += 1
            if em in _NEG_RX_EMOJIS:
                daily_human[p.msk_date][1] += 1
            else:
                daily_human[p.msk_date][0] += 1
        for em in p.mimic_rx:
            mimic_cnt[em] += 1

    h_tot = sum(human_cnt.values())
    m_tot = sum(mimic_cnt.values())
    if h_tot + m_tot == 0:
        return

    fig = _make_fig(1080, 820)
    gs = fig.add_gridspec(2, 2, height_ratios=[1.15, 1.0], left=0.09, right=0.95, top=0.83, bottom=0.10, hspace=0.42, wspace=0.32)

    # Top-left: Human vs Mimic Donut
    ax_p = fig.add_subplot(gs[0, 0])
    ax_p.set_facecolor(THEME_BG)
    ax_p.pie(
        [h_tot, m_tot],
        labels=[f'Люди\n({h_tot:,})'.replace(",", " "), f'Мимики\n({m_tot:,})'.replace(",", " ")],
        autopct='%1.1f%%',
        startangle=130,
        colors=[ACCENT_CYAN, ACCENT_VIOLET],
        wedgeprops=dict(width=0.48, edgecolor=THEME_BG, linewidth=2.2),
        textprops=dict(color=TEXT_MAIN, fontsize=9.2, fontweight='bold'),
        pctdistance=0.75,
    )
    ax_p.set_title('Кто ставит реакции', fontsize=11, fontweight='bold', color=TEXT_MAIN, pad=6)

    # Top-right: Top 10 human reactions (fallback to all if human sparse)
    ax_e = fig.add_subplot(gs[0, 1])
    _style_ax(ax_e, grid_axis='x')
    efont = _get_emoji_font()
    src_cnt = human_cnt if h_tot >= 10 else (human_cnt + mimic_cnt)
    top_e = src_cnt.most_common(8)
    lbls = [e for e, _ in reversed(top_e)]
    vals_h = [human_cnt.get(e, 0) for e in lbls]
    vals_m = [mimic_cnt.get(e, 0) for e in lbls]
    ys = np.arange(len(lbls))
    ax_e.barh(ys, vals_h, color=ACCENT_CYAN, height=0.66, label='Люди')
    ax_e.barh(ys, vals_m, left=vals_h, color=ACCENT_VIOLET, height=0.66, alpha=0.85, label='Мимики')
    ax_e.set_yticks(ys)
    if efont is not None:
        ax_e.set_yticklabels(lbls, fontsize=12.5, fontproperties=efont)
    else:
        ax_e.set_yticklabels([f"#{i + 1}" for i in range(len(lbls))], fontsize=9)
    max_s = max((a + b for a, b in zip(vals_h, vals_m)), default=1)
    ax_e.set_xlim(0, max_s * 1.18)
    ax_e.set_title('Топ реакций (слои: люди + мимики)', fontsize=10.5, fontweight='bold', color=TEXT_MAIN, pad=6)
    ax_e.legend(loc='lower right', fontsize=8)

    # Bottom wide: Daily human Base vs Saja
    ax_d = fig.add_subplot(gs[1, :])
    _style_ax(ax_d)
    if daily_human:
        ds = sorted(daily_human.keys())
        pos_v = np.array([daily_human[d][0] for d in ds])
        neg_v = np.array([-daily_human[d][1] for d in ds])
        xs = np.arange(len(ds))
        ax_d.bar(xs, pos_v, color=ACCENT_MINT, width=0.72, label='База / позитив (люди)')
        ax_d.bar(xs, neg_v, color=ACCENT_ROSE, width=0.72, label='Сажа / негатив (люди)')
        ax_d.axhline(0, color=TEXT_MAIN, linewidth=0.9)
        step = max(1, len(ds) // 8)
        ax_d.set_xticks(xs[::step])
        ax_d.set_xticklabels([d[5:] for d in ds[::step]], rotation=20, ha='right', fontsize=8.2)
        ax_d.set_ylabel('Живых реакций / день')
        ax_d.legend(loc='upper left', fontsize=8.5, ncol=2)
    else:
        ax_d.text(0.5, 0.5, 'Нет живых реакций за 30д', ha='center', va='center', color=TEXT_MUTED)

    _style_header(
        fig,
        "28. Война реакций: люди vs мимики (30д)",
        f"Всего реакций: {h_tot + m_tot:,}  •  Люди: {100 * h_tot / max(h_tot + m_tot, 1):.1f}%  •  Мимики: {100 * m_tot / max(h_tot + m_tot, 1):.1f}%".replace(",", " "),
        accent=ACCENT_CYAN,
    )
    save_chart(images, '28_reaction_war.png', fig=fig)


def _generate_chart_29(thirty_days_ago, c, images, privacy: StatsPrivacyContext):
    """NEW Killer Chart: Abu Economy — Mint vs Burn (30d) + Casino + Abu Yacht Fund."""
    if not _table_exists(c, "UserTransactions"):
        return
    c.execute('''
        SELECT COALESCE(category, 'other') as cat,
               SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END) as pos_sum,
               SUM(CASE WHEN amount < 0 THEN ABS(amount) ELSE 0 END) as neg_sum,
               COUNT(*) as cnt
        FROM UserTransactions
        WHERE timestamp > ?
        GROUP BY cat
    ''', (thirty_days_ago,))
    rows = c.fetchall()
    if not rows:
        return
    cat_map = {r['cat']: (float(r['pos_sum'] or 0), float(r['neg_sum'] or 0), int(r['cnt'] or 0)) for r in rows}

    mint_labels = [
        ('airdrop', 'Аирдропы'),
        ('work', 'Работа'),
        ('daily_airdrop', 'Дейли-дропы'),
        ('daily_digest_reward', 'Награды дайджеста'),
        ('reaction_bonus', 'Бонус за реакции'),
        ('ny_auto_gift', 'Праздничные дары'),
        ('ny_helicopter', 'Вертолёт'),
        ('newbie_grant', 'Старт новичков'),
        ('laundering', 'Отмыв /launder'),
        ('block_rain_in', 'Дождь лива'),
        ('achievement', 'Ачивки'),
        ('achievements', 'Ачивки (доп.)'),
    ]
    burn_labels = [
        ('tax', 'Налог'),
        ('shop', 'Магазин / лутбоксы'),
        ('bank_wealth_tax', 'Налог на богатство'),
        ('burn_rake', 'Сжигание рейка'),
        ('auction', 'Аукционы'),
        ('dossier', 'Досье'),
        ('darknet_buy', 'Даркнет'),
        ('police', 'Штрафы / арест'),
        ('bribe', 'Взятки'),
        ('drop', 'Дропы в тред'),
        ('scout_cost', 'Скауты'),
        ('repair', 'Ремонт шмота'),
        ('block_rain_out', 'Уход в дождь'),
        ('reaction_penalty', 'Штраф за реакции'),
    ]
    m_items = [(lbl, cat_map.get(k, (0, 0, 0))[0]) for k, lbl in mint_labels if cat_map.get(k, (0, 0, 0))[0] > 0]
    b_items = [(lbl, cat_map.get(k, (0, 0, 0))[1]) for k, lbl in burn_labels if cat_map.get(k, (0, 0, 0))[1] > 0]
    pay_fee_30d = 0.0
    pay_vol_30d = 0.0
    pay_cnt_30d = 0
    try:
        from common.pay_stats import collect_pay_tip_stats_sync
        _pst30 = collect_pay_tip_stats_sync(c, thirty_days_ago, time.time())
        pay_fee_30d = _pst30.total_fee
        pay_vol_30d = _pst30.total_volume
        pay_cnt_30d = _pst30.transfer_count
        if pay_fee_30d > 0:
            b_items.append(('Комиссия /pay', pay_fee_30d))
    except Exception:
        pass
    mint_total = sum(v for _, v in m_items)
    burn_total = sum(v for _, v in b_items)
    casino_pos, casino_neg, casino_cnt = cat_map.get('casino', (0, 0, 0))
    bank_pos, bank_neg, bank_cnt = cat_map.get('bank', (0, 0, 0))

    abu_fund = 0.0
    if _table_exists(c, "GlobalStats"):
        try:
            c.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund' LIMIT 1")
            fr = c.fetchone()
            if fr and fr['value'] is not None:
                abu_fund = float(fr['value'])
        except Exception:
            abu_fund = 0.0

    fig = _make_fig(1080, 860)
    gs = fig.add_gridspec(2, 2, height_ratios=[1.55, 0.72], left=0.19, right=0.95, top=0.82, bottom=0.10, hspace=0.45, wspace=0.42)

    ax_m = fig.add_subplot(gs[0, 0])
    _style_ax(ax_m, grid_axis='x')
    if m_items:
        m_items = sorted(m_items, key=lambda kv: kv[1])
        bars = ax_m.barh([k for k, _ in m_items], [v for _, v in m_items], color=ACCENT_MINT, edgecolor=THEME_BG, height=0.65)
        mx = max(v for _, v in m_items) or 1
        for bar, (_, v) in zip(bars, m_items):
            ax_m.text(bar.get_width() + mx * 0.02, bar.get_y() + bar.get_height() / 2, _fmt_num(v), va='center', fontsize=8.4, fontweight='bold', color=TEXT_MAIN)
        ax_m.set_xlim(0, mx * 1.30)
        ax_m.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(nbins=4))
        ax_m.xaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _fmt_num(v)))
    ax_m.set_title(f'Эмиссия (вброс): +{_fmt_num(mint_total)} ₪', fontsize=10.5, fontweight='bold', color=ACCENT_MINT, pad=8)

    ax_b = fig.add_subplot(gs[0, 1])
    _style_ax(ax_b, grid_axis='x')
    if b_items:
        b_items = sorted(b_items, key=lambda kv: kv[1])
        bars = ax_b.barh([k for k, _ in b_items], [v for _, v in b_items], color=ACCENT_ROSE, edgecolor=THEME_BG, height=0.65)
        mx = max(v for _, v in b_items) or 1
        for bar, (_, v) in zip(bars, b_items):
            ax_b.text(bar.get_width() + mx * 0.02, bar.get_y() + bar.get_height() / 2, _fmt_num(v), va='center', fontsize=8.4, fontweight='bold', color=TEXT_MAIN)
        ax_b.set_xlim(0, mx * 1.30)
        ax_b.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(nbins=4))
        ax_b.xaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _fmt_num(v)))
    ax_b.set_title(f'Сжигание (вывод): −{_fmt_num(burn_total)} ₪', fontsize=10.5, fontweight='bold', color=ACCENT_ROSE, pad=8)

    # Bottom KPI cards (full canvas width, zero border clipping)
    ax_k = fig.add_axes([0.04, 0.085, 0.92, 0.16])
    ax_k.set_facecolor(THEME_BG)
    ax_k.set_xlim(0, 1)
    ax_k.set_ylim(-0.08, 1.08)
    ax_k.axis('off')
    net_delta = mint_total - burn_total
    cards = [
        ("Яхта-фонд Абу", f"{_fmt_num(abu_fund)} ₪", ACCENT_AMBER),
        ("Баланс эмиссии", f"{'+' if net_delta >= 0 else '−'}{_fmt_num(abs(net_delta))} ₪", ACCENT_MINT if net_delta <= 0 else ACCENT_ROSE),
        ("Оборот казино", f"{_fmt_num(casino_pos + casino_neg)} ₪", ACCENT_VIOLET),
        ("Оборот банка", f"{_fmt_num(bank_pos + bank_neg)} ₪", ACCENT_CYAN),
    ]
    for i, (lbl, val, col) in enumerate(cards):
        x0 = i * 0.256
        box = FancyBboxPatch((x0, 0.08), 0.232, 0.80, boxstyle='round,pad=0.0,rounding_size=0.04',
                             facecolor=THEME_CARD, edgecolor=col, linewidth=1.4, transform=ax_k.transAxes, clip_on=False)
        ax_k.add_patch(box)
        ax_k.text(x0 + 0.116, 0.65, lbl, ha='center', va='center', fontsize=8.6, color=TEXT_MUTED, transform=ax_k.transAxes)
        ax_k.text(x0 + 0.116, 0.33, val, ha='center', va='center', fontsize=12.0, fontweight='bold', color=col, transform=ax_k.transAxes)

    _style_header(
        fig,
        "29. Экономика Абу: эмиссия и сжигание (30д)",
        f"Транзакций: {sum(v[2] for v in cat_map.values()):,}  •  Казино: {casino_cnt:,}  •  /pay: {pay_cnt_30d} ({_fmt_num(pay_vol_30d)} ₪)".replace(",", " "),
        accent=ACCENT_AMBER,
    )
    save_chart(images, '29_abu_economy.png', fig=fig)


def _generate_chart_30(c, images, privacy: StatsPrivacyContext):
    hp = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT author_id, {_msk_week_sql('MIN(timestamp)')} as first_week, COUNT(*) as posts
        FROM Posts
        WHERE timestamp > ? AND author_id > 0 AND {hp}
        GROUP BY author_id
    ''', (time.time() - 91 * 86400,))
    data = c.fetchall()
    if not data:
        return
    cohort: dict[str, dict[str, int]] = defaultdict(lambda: {'new': 0, 'posts': 0})
    for row in data:
        wk = str(row['first_week'])
        cohort[wk]['new'] += 1
        cohort[wk]['posts'] += int(row['posts'])
    weeks = sorted(cohort.keys())[-13:]
    new_u = [cohort[w]['new'] for w in weeks]
    avg_p = [cohort[w]['posts'] / max(cohort[w]['new'], 1) for w in weeks]
    xs = np.arange(len(weeks))

    fig = _make_fig(1080, 720)
    ax1 = fig.add_axes([0.09, 0.14, 0.81, 0.71])
    _style_ax(ax1)
    ax2 = ax1.twinx()
    ax2.spines['top'].set_visible(False)
    ax2.spines['right'].set_color(THEME_BORDER)
    ax2.tick_params(colors=ACCENT_AMBER, labelsize=8.6)
    ax2.grid(False)

    ax1.bar(xs, new_u, color=ACCENT_BLUE, alpha=0.80, width=0.66, label='Новых авторов')
    ax2.plot(xs, avg_p, color=ACCENT_AMBER, linewidth=2.5, marker='o', markersize=5, label='Ср. постов / автор')
    ax1.set_xticks(xs)
    ax1.set_xticklabels([w.replace('20', '') for w in weeks], rotation=28, ha='right', fontsize=8.4)
    ax1.set_ylabel('Новых авторов', color=ACCENT_BLUE)
    ax2.set_ylabel('Ср. постов на новичка', color=ACCENT_AMBER)
    l1, lb1 = ax1.get_legend_handles_labels()
    l2, lb2 = ax2.get_legend_handles_labels()
    ax1.legend(l1 + l2, lb1 + lb2, loc='upper left', fontsize=8.8)

    _style_header(
        fig,
        "30. Когорты новых авторов (13 нед)",
        f"Всего новичков: {sum(new_u):,}  •  Пик притока: {max(new_u)}/нед".replace(",", " "),
        accent=ACCENT_BLUE,
    )
    save_chart(images, '30_cohorts.png', fig=fig)


# ---------------------------------------------------------------------------
# Charts 31–40: Войны, ИИ-каст и Итоги недели
# ---------------------------------------------------------------------------
def _generate_chart_31(c, images, privacy: StatsPrivacyContext):
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_week_sql()} as wk, board_id, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND board_id IS NOT NULL AND {sh}
        GROUP BY wk, board_id ORDER BY wk
    ''', (time.time() - 84 * 86400,))
    rows = c.fetchall()
    if not rows:
        return
    df = pd.DataFrame(rows)
    top_b = df.groupby('board_id')['cnt'].sum().sort_values(ascending=False).index[:6].tolist()
    df['board_id'] = df['board_id'].apply(lambda b: b if b in top_b else 'прочие')
    df = df.groupby(['wk', 'board_id'], as_index=False)['cnt'].sum()
    piv = df.pivot(index='wk', columns='board_id', values='cnt').fillna(0).sort_index()
    xs = np.arange(len(piv))
    boards = list(piv.columns)

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.10, 0.14, 0.85, 0.71])
    _style_ax(ax)
    ax.stackplot(
        xs,
        [piv[b].values for b in boards],
        labels=[f"/{b}/" if b != 'прочие' else 'прочие' for b in boards],
        colors=PALETTE_MULTI[:len(boards)],
        alpha=0.86,
    )
    step = max(1, len(piv) // 8)
    ax.set_xticks(xs[::step])
    ax.set_xticklabels([w.replace('20', '') for w in piv.index.tolist()[::step]], rotation=25, ha='right', fontsize=8.4)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _fmt_num(v)))
    ax.set_ylabel('Постов в неделю')
    ax.legend(loc='upper left', fontsize=8.5, ncol=2)
    _style_header(
        fig,
        "31. Динамика досок по неделям (12 нед)",
        f"Активных досок в топе: {len(top_b)}  •  Средняя неделя: {_fmt_num(piv.sum(axis=1).mean())} постов",
        accent=ACCENT_AMBER,
    )
    save_chart(images, '31_boards_weekly.png', fig=fig)


def _generate_chart_32(c, images, privacy: StatsPrivacyContext):
    hp = privacy.human_sql
    c.execute(f'''
        SELECT author_id, {_msk_date_sql()} as d
        FROM Posts WHERE timestamp > ? AND {hp}
        GROUP BY author_id, d ORDER BY author_id, d
    ''', (time.time() - 60 * 86400,))
    rows = c.fetchall()
    if not rows:
        return
    ud: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        ud[int(r['author_id'])].add(str(r['d']))
    streaks = []
    for uid, dset in ud.items():
        ds = sorted(dset)
        mx = cur = 1
        for i in range(1, len(ds)):
            d0 = _dt.date.fromisoformat(ds[i - 1])
            d1 = _dt.date.fromisoformat(ds[i])
            if (d1 - d0).days == 1:
                cur += 1
                mx = max(mx, cur)
            else:
                cur = 1
        streaks.append((uid, min(mx, 60), min(len(ds), 60)))
    top15 = sorted(streaks, key=lambda x: (x[1], x[2]), reverse=True)[:15]
    if not top15:
        return
    top15.reverse()
    names = [format_public_author(u, privacy) for u, _, _ in top15]
    vals = [s for _, s, _ in top15]
    acts = [a for _, _, a in top15]
    mx_v = max(vals) or 1

    fig = _make_fig(1080, 900)
    ax = fig.add_axes([0.24, 0.10, 0.70, 0.78])
    _style_ax(ax, grid_axis='x')
    colors = [HEAT_MINT(0.32 + 0.62 * v / mx_v) for v in vals]
    bars = ax.barh(names, vals, color=colors, edgecolor=THEME_BG, height=0.68)
    for bar, v, a in zip(bars, vals, acts):
        ax.text(bar.get_width() + mx_v * 0.015, bar.get_y() + bar.get_height() / 2,
                f"{v}д (из {a} акт.)", va='center', fontsize=8.8, fontweight='bold', color=TEXT_MAIN)
    ax.set_xlim(0, mx_v * 1.32)
    ax.set_xlabel('Серия дней подряд (за последние 60 дней)')
    _style_header(
        fig,
        "32. Стрик-чемпионы: дни подряд (60д)",
        "Самые стойкие публичные авторы  •  Окно строго ограничено 60 днями",
        accent=ACCENT_MINT,
    )
    save_chart(images, '32_streak_champions.png', fig=fig)


def _generate_chart_33(c, images, privacy: StatsPrivacyContext):
    sh = privacy.non_shadow_sql()
    c.execute(f'''
        SELECT {_msk_date_sql()} as d, {_msk_hour_sql()} as h, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND {sh}
        GROUP BY d, h ORDER BY d, h
    ''', (time.time() - 30 * 86400,))
    rows = c.fetchall()
    if not rows:
        return
    day_h: dict[str, np.ndarray] = defaultdict(lambda: np.zeros(24))
    for r in rows:
        day_h[str(r['d'])][int(r['h'])] = r['cnt']
    days = sorted(day_h.keys())
    daily_tot = [int(day_h[d].sum()) for d in days]
    daily_pk = [int(day_h[d].max()) for d in days]
    roll7 = pd.Series(daily_tot).rolling(7, min_periods=1).mean().tolist()
    xs = np.arange(len(days))

    fig = _make_fig(1080, 720)
    ax1 = fig.add_axes([0.09, 0.14, 0.81, 0.71])
    _style_ax(ax1)
    ax2 = ax1.twinx()
    ax2.spines['top'].set_visible(False)
    ax2.tick_params(colors=ACCENT_ROSE, labelsize=8.6)
    ax2.grid(False)

    ax1.bar(xs, daily_tot, color='#26354a', alpha=0.85, label='Постов / сутки')
    ax1.plot(xs, roll7, color=ACCENT_CYAN, linewidth=2.5, label='Тренд 7д')
    ax2.plot(xs, daily_pk, color=ACCENT_ROSE, linewidth=1.8, linestyle='--', marker='o', markersize=3.5, label='Пиковый час')

    step = max(1, len(days) // 8)
    ax1.set_xticks(xs[::step])
    ax1.set_xticklabels([d[5:] for d in days[::step]], rotation=25, ha='right', fontsize=8.4)
    ax1.set_ylabel('Постов в сутки', color=ACCENT_CYAN)
    ax2.set_ylabel('Макс. постов в час', color=ACCENT_ROSE)
    l1, lb1 = ax1.get_legend_handles_labels()
    l2, lb2 = ax2.get_legend_handles_labels()
    ax1.legend(l1 + l2, lb1 + lb2, loc='upper left', fontsize=8.6)

    _style_header(
        fig,
        "33. Темп борды: сутки и пиковый час (30д, МСК)",
        f"Рекордный час: {max(daily_pk)} пст/ч  •  Ср. сутки: {sum(daily_tot) / max(len(daily_tot), 1):.0f}",
        accent=ACCENT_CYAN,
    )
    save_chart(images, '33_velocity.png', fig=fig)


def _generate_chart_34(c, images, privacy: StatsPrivacyContext):
    """NEW: New vs Returning weekly authors + comeback rate (replaces negative Churned Users)."""
    sh = privacy.non_shadow_sql()
    t_now = time.time()
    t_84 = t_now - 84 * 86400
    c.execute(f'''
        SELECT author_id, {_msk_week_sql()} as wk
        FROM Posts WHERE timestamp > ? AND author_id > 0 AND {sh}
        GROUP BY author_id, wk ORDER BY wk
    ''', (t_84,))
    rows = c.fetchall()
    if not rows:
        return
    # Earliest known post per user (for real new vs returning classification)
    c.execute(f'''
        SELECT author_id, {_msk_week_sql('MIN(timestamp)')} as first_wk
        FROM Posts WHERE timestamp > ? AND author_id > 0 AND {sh}
        GROUP BY author_id
    ''', (MIN_VALID_TS,))
    first_map = {int(r['author_id']): str(r['first_wk']) for r in c.fetchall()}

    by_wk: dict[str, set[int]] = defaultdict(set)
    for r in rows:
        by_wk[str(r['wk'])].add(int(r['author_id']))
    weeks = sorted(by_wk.keys())[-12:]
    new_cnts, ret_cnts, ret_pcts = [], [], []
    for wk in weeks:
        users = by_wk[wk]
        nw = sum(1 for u in users if first_map.get(u, wk) == wk)
        rt = len(users) - nw
        new_cnts.append(nw)
        ret_cnts.append(rt)
        ret_pcts.append(100.0 * rt / max(len(users), 1))
    xs = np.arange(len(weeks))

    fig = _make_fig(1080, 720)
    ax1 = fig.add_axes([0.09, 0.14, 0.81, 0.71])
    _style_ax(ax1)
    ax2 = ax1.twinx()
    ax2.spines['top'].set_visible(False)
    ax2.tick_params(colors=ACCENT_AMBER, labelsize=8.6)
    ax2.grid(False)

    ax1.bar(xs, ret_cnts, color=ACCENT_MINT, alpha=0.85, width=0.66, label='Вернувшиеся')
    ax1.bar(xs, new_cnts, bottom=ret_cnts, color=ACCENT_BLUE, alpha=0.88, width=0.66, label='Новые авторы')
    ax2.plot(xs, ret_pcts, color=ACCENT_AMBER, linewidth=2.4, marker='o', markersize=4.5, label='% ядра (возврат)')
    ax2.set_ylim(0, 105)
    ax1.set_xticks(xs)
    ax1.set_xticklabels([w.replace('20', '') for w in weeks], rotation=28, ha='right', fontsize=8.3)
    ax1.set_ylabel('Уникальных авторов')
    ax2.set_ylabel('Доля вернувшихся (%)', color=ACCENT_AMBER)
    l1, lb1 = ax1.get_legend_handles_labels()
    l2, lb2 = ax2.get_legend_handles_labels()
    ax1.legend(l1 + l2, lb1 + lb2, loc='upper left', fontsize=8.5, ncol=2)

    _style_header(
        fig,
        "34. Новые vs вернувшиеся авторы (12 нед)",
        f"Последняя неделя: {ret_cnts[-1]} вернулось / {new_cnts[-1]} новых  •  Ядро: {ret_pcts[-1]:.0f}%",
        accent=ACCENT_MINT,
    )
    save_chart(images, '34_retention.png', fig=fig)


def _generate_chart_35(c, images, privacy: StatsPrivacyContext):
    hp = privacy.human_sql
    c.execute(f'''
        SELECT {_msk_week_sql()} as wk, author_id, COUNT(*) as cnt
        FROM Posts WHERE timestamp > ? AND {hp}
        GROUP BY wk, author_id
    ''', (time.time() - 56 * 86400,))
    rows = c.fetchall()
    if not rows:
        return
    df = pd.DataFrame(rows)
    weeks = sorted(df['wk'].unique())
    if len(weeks) < 3:
        return
    top5 = df.groupby('author_id')['cnt'].sum().sort_values(ascending=False).head(5).index.tolist()
    rank_data: dict[int, list[int]] = {int(uid): [] for uid in top5}
    for wk in weeks:
        wk_df = df[df['wk'] == wk].sort_values('cnt', ascending=False).reset_index(drop=True)
        wk_r = {int(row['author_id']): idx + 1 for idx, row in wk_df.iterrows()}
        for uid in top5:
            rank_data[int(uid)].append(wk_r.get(int(uid), min(len(wk_df) + 1, 15)))

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.09, 0.19, 0.86, 0.66])
    _style_ax(ax, grid_axis='x')
    xs = np.arange(len(weeks))
    for idx, uid in enumerate(top5):
        ranks = rank_data[int(uid)]
        col = PALETTE_MULTI[idx % len(PALETTE_MULTI)]
        lbl = format_public_author(uid, privacy, compact=True)
        ax.plot(xs, ranks, marker='o', linewidth=2.6, markersize=8, color=col, label=lbl, zorder=3)
        for xi, rk in zip(xs, ranks):
            ax.text(xi, rk - 0.22, f'#{rk}', ha='center', va='bottom', fontsize=8, color=col, fontweight='bold')
    ax.set_xticks(xs)
    ax.set_xticklabels([w.replace('20', '') for w in weeks], rotation=22, ha='right', fontsize=8.5)
    max_r = max(max(v) for v in rank_data.values())
    ax.set_ylim(max(max_r + 1, 8), 0.4)
    ax.set_yticks(range(1, min(max(max_r + 1, 8), 16)))
    ax.set_ylabel('Место в рейтинге недели')
    ax.legend(loc='upper center', bbox_to_anchor=(0.5, -0.14), ncol=5, fontsize=8.6, frameon=False)
    _style_header(
        fig,
        "35. Гонка лидеров: топ-5 авторов (8 нед)",
        "Динамика позиций среди публичных живых анонов",
        accent=ACCENT_VIOLET,
    )
    save_chart(images, '35_bump_chart.png', fig=fig)


def _generate_chart_36(cached_posts: list[CachedPost], images, privacy: StatsPrivacyContext):
    """Chronotype scatter using CIRCULAR MEAN hour (atan2(sin, cos)) + real phonetic tag (never 'Анон'!)."""
    by_user: dict[int, list[int]] = defaultdict(list)
    for p in cached_posts:
        if p.is_public_human:
            by_user[p.author_id].append(p.msk_hour)

    rows = []
    for uid, hrs in by_user.items():
        if len(hrs) < 5:
            continue
        ang = np.array(hrs, dtype=float) * (2.0 * math.pi / 24.0)
        mean_ang = math.atan2(float(np.sin(ang).mean()), float(np.cos(ang).mean()))
        if mean_ang < 0:
            mean_ang += 2.0 * math.pi
        mean_h = mean_ang * (24.0 / (2.0 * math.pi))
        if mean_h < 6:
            lbl, col = 'Ночник (00–06)', ACCENT_VIOLET
        elif mean_h < 12:
            lbl, col = 'Утренник (06–12)', ACCENT_AMBER
        elif mean_h < 18:
            lbl, col = 'Дневник (12–18)', ACCENT_CYAN
        else:
            lbl, col = 'Вечерник (18–24)', ACCENT_ROSE
        rows.append({'uid': uid, 'mean_hour': mean_h, 'posts': len(hrs), 'lbl': lbl, 'col': col})
    if not rows:
        return
    df = pd.DataFrame(rows)

    fig = _make_fig(1080, 720)
    ax = fig.add_axes([0.10, 0.14, 0.85, 0.71])
    _style_ax(ax, grid_axis='both')
    # Annotate top-3 per chronotype with simple vertical stagger so nearby points don't collide
    y_span = max(float(df['posts'].max()), 1.0)
    placed: list[tuple[float, float]] = []
    for lbl, grp in df.groupby('lbl'):
        col = grp['col'].iloc[0]
        ax.scatter(grp['mean_hour'], grp['posts'], c=col, s=grp['posts'].clip(upper=600) * 0.75 + 28,
                   alpha=0.78, edgecolors='#ffffff', linewidths=0.55, label=lbl)
        for _, row in grp.nlargest(3, 'posts').iterrows():
            short = format_public_author(int(row['uid']), privacy, compact=True)
            hx, py = float(row['mean_hour']), float(row['posts'])
            dy_pts = 6
            for px_prev, py_prev in placed:
                if abs(hx - px_prev) < 2.2 and abs(py - py_prev) < y_span * 0.10:
                    dy_pts += 12
            placed.append((hx, py))
            ha = 'right' if hx > 21.2 else 'left'
            dx_pts = -6 if hx > 21.2 else 5
            ax.annotate(short, (hx, py), fontsize=7.9, fontweight='bold',
                        color=col, ha=ha, xytext=(dx_pts, dy_pts), textcoords='offset points')

    for xline, col in ((6, ACCENT_AMBER), (12, ACCENT_CYAN), (18, ACCENT_ROSE)):
        ax.axvline(xline, color=col, linestyle='--', alpha=0.45, linewidth=1.1)
    ax.set_xlim(-0.5, 24.0)
    ax.set_xticks(range(0, 25, 2))
    ax.set_xticklabels([f'{h:02d}:00' for h in range(0, 25, 2)], fontsize=8.4)
    ax.set_xlabel('Круговой средний час активности (МСК)')
    ax.set_ylabel('Постов за 30 дней')
    ax.legend(loc='upper left', fontsize=8.6, ncol=2)

    all_ang = np.array([p.msk_hour for p in cached_posts if p.is_public_human], dtype=float) * (2.0 * math.pi / 24.0)
    b_ang = math.atan2(float(np.sin(all_ang).mean()), float(np.cos(all_ang).mean()))
    b_h = (b_ang if b_ang >= 0 else b_ang + 2 * math.pi) * (24.0 / (2.0 * math.pi))
    _style_header(
        fig,
        "36. Хронотипы анонов (30д, МСК)",
        f"Публичных авторов (≥5 пст): {len(df)}  •  Средний час борды: {int(b_h):02d}:{int((b_h % 1) * 60):02d} МСК",
        accent=ACCENT_AMBER,
    )
    save_chart(images, '36_chronotype.png', fig=fig)


def _generate_chart_37(cached_posts: list[CachedPost], thirty_days_ago: float, c: sqlite3.Cursor, images, privacy: StatsPrivacyContext):
    """NEW Killer Chart: AI Cast Activity, Voice Transcriptions, Music Roasts & ModQueue (30d)."""
    ai_posts = sum(1 for p in cached_posts if p.is_ai)
    human_posts = sum(1 for p in cached_posts if p.is_public_human)
    ai_keys = {(p.board_id, p.post_num) for p in cached_posts if p.is_ai}
    human_replies_to_ai = sum(1 for p in cached_posts if p.is_public_human and p.reply_to is not None and (p.board_id, p.reply_to) in ai_keys)

    persona_counts: list[tuple[str, int]] = []
    persona_names = {
        'cyberchad': 'Киберчед',
        'oldfag_2007': 'Олдфаг',
        'night_doomer': 'Думер',
        'waifu': 'Вайфу',
        'interrogator': 'Дознаватель',
        'bunker_schizo': 'Шизик',
    }
    if _table_exists(c, "PersonaMemory"):
        try:
            c.execute("SELECT last_persona, SUM(COALESCE(interaction_count, 1)) as s FROM PersonaMemory GROUP BY last_persona ORDER BY s DESC LIMIT 6")
            persona_counts = [(persona_names.get(str(r['last_persona']), str(r['last_persona'])), int(r['s'] or 0)) for r in c.fetchall() if r['last_persona']]
        except Exception:
            pass

    voice_30 = 0
    if _table_exists(c, "VoiceTranscriptions"):
        try:
            c.execute("SELECT COUNT(*) as n FROM VoiceTranscriptions WHERE created_at > ?", (thirty_days_ago,))
            voice_30 = int((c.fetchone() or {}).get('n', 0) or 0)
        except Exception:
            pass

    roast_30, roast_avg = 0, 0.0
    if _table_exists(c, "MusicRoasts"):
        try:
            c.execute("SELECT COUNT(*) as n, AVG(score) as a FROM MusicRoasts WHERE timestamp > ?", (thirty_days_ago,))
            rr = c.fetchone() or {}
            roast_30 = int(rr.get('n', 0) or 0)
            roast_avg = float(rr.get('a', 0) or 0)
        except Exception:
            pass

    mod_30 = 0
    if _table_exists(c, "ModQueue"):
        try:
            c.execute("SELECT COUNT(*) as n FROM ModQueue WHERE created_at > ?", (thirty_days_ago,))
            mod_30 = int((c.fetchone() or {}).get('n', 0) or 0)
        except Exception:
            pass

    fig = _make_fig(1080, 820)
    gs = fig.add_gridspec(2, 2, height_ratios=[1.2, 0.9], left=0.14, right=0.95, top=0.82, bottom=0.10, hspace=0.45, wspace=0.35)

    # Top-left: AI vs Human share
    ax_s = fig.add_subplot(gs[0, 0])
    ax_s.set_facecolor(THEME_BG)
    if ai_posts + human_posts > 0:
        ax_s.pie(
            [ai_posts, human_posts],
            labels=[f'ИИ / бот\n({ai_posts:,})'.replace(",", " "), f'Люди\n({human_posts:,})'.replace(",", " ")],
            autopct='%1.1f%%', startangle=130,
            colors=[ACCENT_VIOLET, ACCENT_BLUE],
            wedgeprops=dict(width=0.48, edgecolor=THEME_BG, linewidth=2.2),
            textprops=dict(color=TEXT_MAIN, fontsize=9.2, fontweight='bold'),
            pctdistance=0.75,
        )
    else:
        ax_s.text(0.5, 0.5, 'Нет данных', ha='center', va='center', color=TEXT_MUTED)
    ax_s.set_title('Доля ИИ в общем потоке', fontsize=10.5, fontweight='bold', color=TEXT_MAIN, pad=6)

    # Top-right: Persona interactions snapshot (last_persona memory)
    ax_p = fig.add_subplot(gs[0, 1])
    _style_ax(ax_p, grid_axis='x')
    if persona_counts:
        p_rev = list(reversed(persona_counts))
        bars = ax_p.barh([k for k, _ in p_rev], [v for _, v in p_rev], color=PALETTE_MULTI[:len(p_rev)], edgecolor=THEME_BG, height=0.62)
        mx = max(v for _, v in p_rev) or 1
        for bar, (_, v) in zip(bars, p_rev):
            ax_p.text(bar.get_width() + mx * 0.02, bar.get_y() + bar.get_height() / 2, str(v), va='center', fontsize=8.8, fontweight='bold', color=TEXT_MAIN)
        ax_p.set_xlim(0, mx * 1.25)
    else:
        ax_p.text(0.5, 0.5, 'Память персон пуста', ha='center', va='center', color=TEXT_MUTED)
    ax_p.set_title('Взаимодействия по персонам*', fontsize=10.5, fontweight='bold', color=TEXT_MAIN, pad=6)

    # Bottom KPI cards
    ax_k = fig.add_subplot(gs[1, :])
    ax_k.set_facecolor(THEME_BG)
    ax_k.set_xlim(0, 1)
    ax_k.set_ylim(0, 1)
    ax_k.axis('off')
    cards = [
        ("Ответов людей ИИ", f"{human_replies_to_ai:,}".replace(",", " "), ACCENT_CYAN),
        ("Расшифровано ГС", f"{voice_30:,}".replace(",", " "), ACCENT_MINT),
        ("Муз-роастов", f"{roast_30:,} ({roast_avg:.1f}/10)" if roast_30 else "0", ACCENT_AMBER),
        ("На проверке мод.", f"{mod_30:,}".replace(",", " "), ACCENT_ROSE),
    ]
    for i, (lbl, val, col) in enumerate(cards):
        x0 = 0.01 + i * 0.252
        box = FancyBboxPatch((x0, 0.14), 0.224, 0.72, boxstyle='round,pad=0.0,rounding_size=0.04',
                             facecolor=THEME_CARD, edgecolor=col, linewidth=1.4, transform=ax_k.transAxes, clip_on=False)
        ax_k.add_patch(box)
        ax_k.text(x0 + 0.112, 0.65, lbl, ha='center', va='center', fontsize=8.5, color=TEXT_MUTED, transform=ax_k.transAxes)
        ax_k.text(x0 + 0.112, 0.35, val, ha='center', va='center', fontsize=12.0, fontweight='bold', color=col, transform=ax_k.transAxes)

    _style_header(
        fig,
        "37. ИИ-каст, голосовые и муз-роасты (30д)",
        "*Распределение по последней активной персоне в памяти (PersonaMemory)",
        accent=ACCENT_VIOLET,
    )
    save_chart(images, '37_ai_cast_lab.png', fig=fig)


def _generate_chart_38(cached_posts: list[CachedPost], images):
    """FIXED Emoji Board: pure base emojis only — zero U+FE0F dotted circles, zero ZWJ blanks, zero skin tones."""
    em_cnt: Counter[str] = Counter()
    for p in cached_posts:
        if p.is_public_human and p.text:
            em_cnt.update(_extract_clean_emojis(p.text))
    top_em = em_cnt.most_common(20)
    if not top_em:
        return

    emojis = [e for e, _ in top_em]
    counts = [v for _, v in top_em]
    max_v = max(counts) or 1
    efont = _get_emoji_font()

    fig = _make_fig(1080, 860)
    ax = fig.add_axes([0.11, 0.10, 0.83, 0.76])
    _style_ax(ax, grid_axis='x')
    colors = [plt.colormaps['YlOrRd'](0.34 + 0.60 * v / max_v) for v in counts]
    bars = ax.barh(range(len(emojis)), counts, color=colors, edgecolor=THEME_BG, height=0.68)
    ax.set_yticks(range(len(emojis)))
    if efont is not None:
        ax.set_yticklabels(emojis, fontsize=13.5, fontproperties=efont)
    else:
        ax.set_yticklabels([f"U+{ord(e):04X}" for e in emojis], fontsize=8.8)
    for bar, v in zip(bars, counts):
        ax.text(bar.get_width() + max_v * 0.015, bar.get_y() + bar.get_height() / 2,
                f"{v:,}".replace(",", " "), va='center', fontsize=9, fontweight='bold', color=TEXT_MAIN)
    ax.set_xlim(0, max_v * 1.18)
    ax.invert_yaxis()
    ax.set_xlabel('Упоминаний в текстах публичных постов')
    _style_header(
        fig,
        "38. Топ-20 эмодзи в постах (30д)",
        "Без невидимых модификаторов (VS16 / ZWJ / тон кожи)  •  Только живые люди",
        accent=ACCENT_AMBER,
    )
    save_chart(images, '38_emoji_board.png', fig=fig)


def _generate_chart_39(thirty_days_ago, c: sqlite3.Cursor, images):
    """NEW Killer Chart: Non-Lethal Combat Wars & Lootboxes (UserDailyLimits + rob + active_items)."""
    combat_map = {
        'shield': 'Щит защиты',
        'tinfoil': 'Шапочка из фольги',
        'janitor': 'Вызов дворника',
        'pills': 'Таблетки / антидот',
        'bribe': 'Взятка',
        'knife': 'Заточка',
        'badge_druzhinnik': 'Значок дружинника',
        'mute': 'Локальный мут',
        'partyvan': 'Пативэн / КПЗ',
        'flag_ua': 'Флаг UA',
        'flag_ru': 'Флаг RU',
        'laxative': 'Слабительное',
        'shit': 'Говномёт',
        'schizopill': 'Шизо-таблетка',
        'cyberchad_amulet': 'Амулет Киберчеда',
        'ksiva_polkovnik': 'Ксива полковника',
    }
    loot_map = {
        'lootbox_trash': 'Треш-кейс (150 ₪)',
        'lootbox_gold': 'Золотой сейф (500 ₪)',
        'lootbox_whale': 'Кит-сейф (50K+ ₪)',
    }

    item_counts: dict[str, int] = {}
    if _table_exists(c, "UserDailyLimits"):
        try:
            c.execute("SELECT item, SUM(COALESCE(count, 0)) as s FROM UserDailyLimits GROUP BY item")
            item_counts = {str(r['item']): int(r['s'] or 0) for r in c.fetchall()}
        except Exception:
            item_counts = {}

    rob_30, rob_vol = 0, 0.0
    if _table_exists(c, "UserTransactions"):
        try:
            c.execute("SELECT COUNT(*) as n, SUM(ABS(amount)) as v FROM UserTransactions WHERE category='rob' AND timestamp > ?", (thirty_days_ago,))
            rr = c.fetchone() or {}
            rob_30 = int(rr.get('n', 0) or 0)
            rob_vol = float(rr.get('v', 0) or 0)
        except Exception:
            pass

    gear_holders = 0
    if _table_exists(c, "Users") and "active_items" in _table_columns(c, "Users"):
        try:
            c.execute("SELECT COUNT(*) as n FROM Users WHERE active_items IS NOT NULL AND active_items != '{}' AND active_items != ''")
            gear_holders = int((c.fetchone() or {}).get('n', 0) or 0)
        except Exception:
            pass

    t7 = time.time() - 7 * 86400
    arena_7d = 0
    if _table_exists(c, "Votemutes"):
        try:
            c.execute("SELECT COUNT(*) as n FROM Votemutes WHERE created_at > ?", (t7,))
            arena_7d += int((c.fetchone() or {}).get('n', 0) or 0)
        except Exception:
            pass
    if _table_exists(c, "Auctions"):
        try:
            c.execute("SELECT COUNT(*) as n FROM Auctions WHERE created_at > ?", (t7,))
            arena_7d += int((c.fetchone() or {}).get('n', 0) or 0)
        except Exception:
            pass
    if _table_exists(c, "UserTransactions"):
        try:
            c.execute("SELECT COUNT(*) as n FROM UserTransactions WHERE category IN ('court_bet','bet_stake','rr_pvp','ttt') AND timestamp > ?", (t7,))
            arena_7d += int((c.fetchone() or {}).get('n', 0) or 0)
        except Exception:
            pass

    if not item_counts and rob_30 == 0:
        return

    c_items = sorted(
        [(lbl, item_counts.get(k, 0)) for k, lbl in combat_map.items() if item_counts.get(k, 0) > 0],
        key=lambda kv: kv[1],
    )[-12:]
    l_items = [(lbl, item_counts.get(k, 0)) for k, lbl in loot_map.items() if item_counts.get(k, 0) > 0]

    fig = _make_fig(1080, 860)
    gs = fig.add_gridspec(2, 2, height_ratios=[1.55, 0.72], left=0.22, right=0.95, top=0.82, bottom=0.10, hspace=0.46, wspace=0.45)

    ax_c = fig.add_subplot(gs[0, 0])
    _style_ax(ax_c, grid_axis='x')
    if c_items:
        mx = max(v for _, v in c_items) or 1
        bars = ax_c.barh([k for k, _ in c_items], [v for _, v in c_items], color=ACCENT_ROSE, edgecolor=THEME_BG, height=0.66)
        for bar, (_, v) in zip(bars, c_items):
            ax_c.text(bar.get_width() + mx * 0.02, bar.get_y() + bar.get_height() / 2, str(v), va='center', fontsize=8.6, fontweight='bold', color=TEXT_MAIN)
        ax_c.set_xlim(0, mx * 1.25)
    ax_c.set_title('Топ приёмов и защиты (накоплено)', fontsize=10.2, fontweight='bold', color=TEXT_MAIN, pad=8)

    ax_l = fig.add_subplot(gs[0, 1])
    _style_ax(ax_l, grid_axis='y')
    if l_items:
        xs = np.arange(len(l_items))
        vals = [v for _, v in l_items]
        cols = [TEXT_MUTED, ACCENT_AMBER, ACCENT_CYAN][:len(l_items)]
        bars = ax_l.bar(xs, vals, color=cols, edgecolor=THEME_BG, width=0.58)
        mx = max(vals) or 1
        for bar, v in zip(bars, vals):
            ax_l.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + mx * 0.03, str(v), ha='center', fontsize=10, fontweight='bold', color=TEXT_MAIN)
        ax_l.set_xticks(xs)
        ax_l.set_xticklabels([k.split(' (')[0] for k, _ in l_items], rotation=18, ha='right', fontsize=8.4)
        ax_l.set_ylim(0, mx * 1.24)
    else:
        ax_l.text(0.5, 0.5, 'Нет открытий', ha='center', va='center', color=TEXT_MUTED)
    ax_l.set_title('Открыто кейсов и сейфов', fontsize=10.2, fontweight='bold', color=TEXT_MAIN, pad=8)

    ax_k = fig.add_axes([0.04, 0.085, 0.92, 0.16])
    ax_k.set_facecolor(THEME_BG)
    ax_k.set_xlim(0, 1)
    ax_k.set_ylim(-0.08, 1.08)
    ax_k.axis('off')
    cards = [
        ("Грабежей (30д)", f"{rob_30:,}".replace(",", " "), ACCENT_ROSE),
        ("Оборот /rob (30д)", f"{_fmt_num(rob_vol)} ₪", ACCENT_AMBER),
        ("Владельцев шмота", f"{gear_holders:,}".replace(",", " "), ACCENT_CYAN),
        ("Арена и вотумы (7д)", f"{arena_7d:,}".replace(",", " "), ACCENT_VIOLET),
    ]
    for i, (lbl, val, col) in enumerate(cards):
        x0 = i * 0.256
        box = FancyBboxPatch((x0, 0.08), 0.232, 0.80, boxstyle='round,pad=0.0,rounding_size=0.04',
                             facecolor=THEME_CARD, edgecolor=col, linewidth=1.4, transform=ax_k.transAxes, clip_on=False)
        ax_k.add_patch(box)
        ax_k.text(x0 + 0.116, 0.65, lbl, ha='center', va='center', fontsize=8.5, color=TEXT_MUTED, transform=ax_k.transAxes)
        ax_k.text(x0 + 0.116, 0.33, val, ha='center', va='center', fontsize=12.0, fontweight='bold', color=col, transform=ax_k.transAxes)

    _style_header(
        fig,
        "39. Нелетальные войны и лутбоксы",
        "Накопленная статистика предметов, защиты, кейсов и грабежей (без скрытых профилей)",
        accent=ACCENT_ROSE,
    )
    save_chart(images, '39_combat_lootboxes.png', fig=fig)


def _generate_digest_narrative(facts: dict[str, Any], wall_budget_sec: float = 35.0) -> Optional[str]:
    """Generates one crisp ironic paragraph using capped wall-clock timeout (no 30x50s hang)."""
    try:
        import requests as _req
        from common.token_pool import groq_pool, google_pool
        from common.text_utils import clean_ai_thinking
        from common.secret_redaction import secret_fingerprint
    except Exception:
        return None

    prompt = (
        "Ты остроумный хроникёр анонимной имиджборды ТГАЧ. Сводка за 7 дней (строго без скрытых профилей):\n"
        f"{json.dumps(facts, ensure_ascii=False)}\n\n"
        "Напиши ровно ОДИН ёмкий, живой и слегка ироничный абзац (2–3 коротких предложения, до 380 символов). "
        "Обязательно упомяни динамику активности и один яркий факт (экономика, реакции или война предметов). "
        "Без упоминания названий ИИ-моделей, без кавычек, без заголовков, без смайликов."
    )

    def _clean(raw: str) -> str:
        s = re.sub(r'<think>.*?</think>', '', raw or '', flags=re.DOTALL)
        if '<think>' in s:
            s = re.sub(r'<think>.*', '', s, flags=re.DOTALL)
        s = clean_ai_thinking(s)
        return s.replace('**', '').replace('"', '').replace('`', '').strip()

    deadline = time.monotonic() + wall_budget_sec
    session = _req.Session()
    session.trust_env = False
    try:
        # 1. Groq (2 models × up to 2 keys, strict remaining timeout)
        for model in ('qwen/qwen3.8-27b', 'openai/gpt-oss-120b'):
            keys = (groq_pool.get_all_active_tokens(model=model) or [])[:2]
            for key in keys:
                rem = deadline - time.monotonic()
                if rem < 2.0:
                    return None
                try:
                    resp = session.post(
                        'https://api.groq.com/openai/v1/chat/completions',
                        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
                        json={
                            'model': model,
                            'messages': [
                                {'role': 'system', 'content': 'Ты редактор еженедельной хроники форума.'},
                                {'role': 'user', 'content': prompt},
                            ],
                            'max_tokens': 512,
                            'temperature': 0.72,
                        },
                        timeout=min(12.0, rem),
                    )
                    if resp.status_code == 200:
                        txt = _clean(resp.json()['choices'][0]['message']['content'])
                        if len(txt) > 30:
                            return txt
                    elif resp.status_code == 429:
                        groq_pool.penalize_token(key, 120.0, model=model)
                    elif resp.status_code in (401, 403):
                        groq_pool.ban_token(key)
                        _CHART_LOGGER.warning("[Chart 40] Groq key %s rejected (%s)", secret_fingerprint(key), resp.status_code)
                    elif resp.status_code == 404:
                        groq_pool.penalize_token(key, 600.0, model=model)
                        break
                except Exception as exc:
                    _CHART_LOGGER.warning("[Chart 40] Groq %s failed: %s", model, exc)

        # 2. Gemini fallback (2 models × up to 2 keys)
        for g_model in ('gemini-3.1-flash-lite', 'gemini-3.5-flash-lite'):
            keys = (google_pool.get_all_active_tokens(model=g_model) or [])[:2]
            for key in keys:
                rem = deadline - time.monotonic()
                if rem < 2.0:
                    return None
                try:
                    resp = session.post(
                        f'https://generativelanguage.googleapis.com/v1beta/models/{g_model}:generateContent',
                        headers={'Content-Type': 'application/json', 'x-goog-api-key': key},
                        json={
                            'systemInstruction': {'parts': [{'text': 'Ты редактор еженедельной хроники форума.'}]},
                            'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
                            'generationConfig': {'temperature': 0.72},
                        },
                        timeout=min(12.0, rem),
                    )
                    if resp.status_code == 200:
                        cands = resp.json().get('candidates') or []
                        parts = ((cands[0].get('content') or {}).get('parts') or []) if cands else []
                        raw_g = ''.join(str(p.get('text', '')) for p in parts if isinstance(p, dict) and p.get('thought') is not True)
                        txt = _clean(raw_g)
                        if len(txt) > 30:
                            return txt
                    elif resp.status_code == 429:
                        google_pool.penalize_token(key, 120.0, model=g_model)
                    elif resp.status_code in (401, 403):
                        google_pool.ban_token(key)
                        _CHART_LOGGER.warning("[Chart 40] Gemini key %s rejected (%s)", secret_fingerprint(key), resp.status_code)
                    elif resp.status_code == 404:
                        google_pool.penalize_token(key, 600.0, model=g_model)
                        break
                except Exception as exc:
                    _CHART_LOGGER.warning("[Chart 40] Gemini %s failed: %s", g_model, exc)
    finally:
        session.close()
    return None


def _compute_weekly_summary(
    cached_posts: list[CachedPost],
    c: sqlite3.Cursor,
    privacy: StatsPrivacyContext,
    *,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Computes one unified 7-day privacy-safe snapshot used by Chart 40, album captions, and Sunday Chronicle."""
    from common.pay_stats import collect_pay_tip_stats_sync

    ref_now = float(now_ts if now_ts is not None else time.time())
    t7 = ref_now - 7 * 86400
    t14 = ref_now - 14 * 86400
    week_posts = [p for p in cached_posts if p.ts > t7]
    prev_posts = [p for p in cached_posts if t14 < p.ts <= t7]
    posts_7d = len(week_posts)
    posts_prev = len(prev_posts)
    delta_posts = ((posts_7d - posts_prev) / posts_prev * 100.0) if posts_prev > 0 else 0.0

    pub_week_authors = {p.author_id for p in week_posts if p.is_public_human}
    pub_prev_authors = {p.author_id for p in prev_posts if p.is_public_human}
    uniq_7d = len(pub_week_authors)
    delta_wau = ((uniq_7d - len(pub_prev_authors)) / len(pub_prev_authors) * 100.0) if pub_prev_authors else 0.0

    top_counter = Counter(p.author_id for p in week_posts if p.is_public_human)
    top_authors: list[tuple[str, int]] = [
        (format_public_author(uid, privacy, compact=True), cnt)
        for uid, cnt in top_counter.most_common(3)
    ]
    top_label, top_cnt = top_authors[0] if top_authors else ("—", 0)

    board_counter = Counter(p.board_id for p in week_posts if p.board_id)
    top_boards = board_counter.most_common(4)

    h_pos = sum(1 for p in week_posts for em in p.human_rx if em not in _NEG_RX_EMOJIS)
    h_neg = sum(1 for p in week_posts for em in p.human_rx if em in _NEG_RX_EMOJIS)
    human_rx_7d = h_pos + h_neg
    mimic_rx_7d = sum(len(p.mimic_rx) for p in week_posts)
    baza_pct = round(100.0 * h_pos / max(human_rx_7d, 1), 1) if human_rx_7d else 0.0

    swear_hits = sum(1 for p in week_posts if p.is_public_human and p.text and _SWEAR_RE.search(p.text.lower()))
    pub_cnt = max(sum(1 for p in week_posts if p.is_public_human), 1)
    toxic_pct = round(100.0 * swear_hits / pub_cnt, 1)

    day_h: Counter[tuple[str, int]] = Counter((p.msk_date, p.msk_hour) for p in week_posts)
    peak_slot = day_h.most_common(1)[0] if day_h else (("—", 0), 0)
    peak_short = f"{peak_slot[0][0][5:]} {peak_slot[0][1]:02d}:00" if peak_slot[0][0] != "—" else "—"
    top_words = Counter(w for p in week_posts if p.is_public_human for w in _tokenize_clean_words(p.text, privacy)).most_common(5)
    top_words_clean = [w for w, _ in top_words if not _SWEAR_RE.search(w)]

    pay_stats = collect_pay_tip_stats_sync(c, t7, ref_now) if _table_exists(c, "UserTransactions") else None
    if pay_stats is None:
        from common.pay_stats import PayTipStats
        pay_stats = PayTipStats()

    burn_7d = mint_7d = casino_vol_7d = bank_vol_7d = rob_vol_7d = 0.0
    arena_events = casino_cnt_7d = bank_cnt_7d = rob_cnt_7d = court_bets_7d = bet_stakes_7d = rr_pvp_7d = 0
    if _table_exists(c, "UserTransactions"):
        try:
            c.execute('''
                SELECT
                    SUM(CASE WHEN category IN ('tax','bank_wealth_tax','shop','burn_rake','auction','dossier','darknet_buy','police','bribe','drop','scout_cost','repair','block_rain_out','reaction_penalty') AND amount < 0 THEN ABS(amount) ELSE 0 END) as burn,
                    SUM(CASE WHEN category IN ('work','airdrop','daily_airdrop','daily_digest_reward','reaction_bonus','ny_auto_gift','ny_helicopter','newbie_grant','laundering','block_rain_in','achievement','achievements') AND amount > 0 THEN amount ELSE 0 END) as mint,
                    SUM(CASE WHEN category='casino' THEN ABS(amount) ELSE 0 END) as cas_vol,
                    SUM(CASE WHEN category='casino' THEN 1 ELSE 0 END) as cas_cnt,
                    SUM(CASE WHEN category='bank' THEN ABS(amount) ELSE 0 END) as bnk_vol,
                    SUM(CASE WHEN category='bank' THEN 1 ELSE 0 END) as bnk_cnt,
                    SUM(CASE WHEN category='rob' THEN ABS(amount) ELSE 0 END) as rob_vol,
                    SUM(CASE WHEN category='rob' THEN 1 ELSE 0 END) as rob_cnt,
                    SUM(CASE WHEN category='court_bet' THEN 1 ELSE 0 END) as c_bet,
                    SUM(CASE WHEN category='bet_stake' THEN 1 ELSE 0 END) as b_stake,
                    SUM(CASE WHEN category='rr_pvp' THEN 1 ELSE 0 END) as rr_cnt,
                    SUM(CASE WHEN category IN ('auction','court_bet','bet_stake','rr_pvp','ttt') THEN 1 ELSE 0 END) as ev
                FROM UserTransactions WHERE timestamp > ?
            ''', (t7,))
            er = c.fetchone() or {}
            burn_7d = float(er.get('burn') or 0) + float(pay_stats.total_fee or 0)
            mint_7d = float(er.get('mint') or 0)
            casino_vol_7d = float(er.get('cas_vol') or 0)
            casino_cnt_7d = int(er.get('cas_cnt') or 0)
            bank_vol_7d = float(er.get('bnk_vol') or 0)
            bank_cnt_7d = int(er.get('bnk_cnt') or 0)
            rob_vol_7d = float(er.get('rob_vol') or 0)
            rob_cnt_7d = int(er.get('rob_cnt') or 0)
            court_bets_7d = int(er.get('c_bet') or 0)
            bet_stakes_7d = int(er.get('b_stake') or 0)
            rr_pvp_7d = int(er.get('rr_cnt') or 0)
            arena_events = int(er.get('ev') or 0)
        except Exception:
            pass

    abu_fund = 0.0
    if _table_exists(c, "GlobalStats"):
        try:
            c.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund' LIMIT 1")
            fr = c.fetchone()
            if fr and fr['value'] is not None:
                abu_fund = float(fr['value'])
        except Exception:
            pass

    drops_7d = 0
    drops_vol = 0.0
    if _table_exists(c, "MoneyDrops"):
        try:
            c.execute("SELECT COUNT(*) as n, SUM(COALESCE(amount,0)) as v FROM MoneyDrops WHERE status='claimed' AND created_at > ?", (t7,))
            dr = c.fetchone() or {}
            drops_7d = int(dr.get('n') or 0)
            drops_vol = float(dr.get('v') or 0)
        except Exception:
            pass

    def _safe_count_since(tbl: str, ts_col: str) -> int:
        if not _table_exists(c, tbl):
            return 0
        try:
            if ts_col not in _table_columns(c, tbl):
                return 0
            c.execute(f"SELECT COUNT(*) as n FROM {tbl} WHERE {ts_col} > ?", (t7,))
            return int((c.fetchone() or {}).get('n') or 0)
        except Exception:
            return 0

    votemutes_7d = _safe_count_since("Votemutes", "created_at")
    auctions_7d = _safe_count_since("Auctions", "created_at")
    market_7d = _safe_count_since("MarketListings", "created_at")
    voices_7d = _safe_count_since("VoiceTranscriptions", "created_at")
    music_roasts_7d = _safe_count_since("MusicRoasts", "timestamp")
    digests_7d = _safe_count_since("DailyDigestHistory", "created_at")

    record_day_str = "—"
    if _table_exists(c, "DailyDigestHistory"):
        try:
            c.execute("SELECT digest_date, total_posts FROM DailyDigestHistory ORDER BY digest_date DESC LIMIT 7")
            dd = c.fetchall()
            if dd:
                best = max(dd, key=lambda r: int(r['total_posts'] or 0))
                record_day_str = f"{best['digest_date']} ({int(best['total_posts'] or 0):,})".replace(",", " ")
        except Exception:
            pass

    start_msk = _dt.datetime.fromtimestamp(t7, tz=_dt.timezone.utc).astimezone(MSK_TZ).strftime("%d.%m")
    end_msk = _dt.datetime.fromtimestamp(ref_now, tz=_dt.timezone.utc).astimezone(MSK_TZ).strftime("%d.%m.%Y")

    return {
        "date_range_msk": f"{start_msk}–{end_msk} МСК",
        "posts_7d": posts_7d,
        "posts_prev": posts_prev,
        "delta_posts": round(delta_posts, 1),
        "uniq_7d": uniq_7d,
        "uniq_prev": len(pub_prev_authors),
        "delta_wau": round(delta_wau, 1),
        "top_authors": top_authors,
        "top_label": top_label,
        "top_cnt": top_cnt,
        "top_boards": top_boards,
        "human_rx_7d": human_rx_7d,
        "human_pos_7d": h_pos,
        "human_neg_7d": h_neg,
        "mimic_rx_7d": mimic_rx_7d,
        "baza_pct": baza_pct,
        "toxic_pct": toxic_pct,
        "peak_slot_str": f"{peak_slot[0][0]} {peak_slot[0][1]:02d}:00 ({peak_slot[1]} пст)" if peak_slot[0][0] != "—" else "—",
        "peak_short": peak_short,
        "top_words": [w for w, _ in top_words],
        "top_words_clean": top_words_clean,
        "record_day_str": record_day_str,
        "pay_stats": pay_stats,
        "pay_count_7d": pay_stats.transfer_count,
        "pay_vol_7d": pay_stats.total_volume,
        "pay_fee_7d": pay_stats.total_fee,
        "isolated_uids": set(privacy.isolated_uids),
        "burn_7d": burn_7d,
        "mint_7d": mint_7d,
        "abu_fund": abu_fund,
        "casino_vol_7d": casino_vol_7d,
        "casino_cnt_7d": casino_cnt_7d,
        "bank_vol_7d": bank_vol_7d,
        "bank_cnt_7d": bank_cnt_7d,
        "rob_vol_7d": rob_vol_7d,
        "rob_cnt_7d": rob_cnt_7d,
        "court_bets_7d": court_bets_7d,
        "bet_stakes_7d": bet_stakes_7d,
        "rr_pvp_7d": rr_pvp_7d,
        "arena_events": arena_events,
        "drops_7d": drops_7d,
        "drops_vol": drops_vol,
        "votemutes_7d": votemutes_7d,
        "auctions_7d": auctions_7d,
        "market_7d": market_7d,
        "voices_7d": voices_7d,
        "music_roasts_7d": music_roasts_7d,
        "digests_7d": digests_7d,
    }


def build_weekly_chronicle_text(summary: dict[str, Any]) -> str:
    """Renders the connected Sunday Weekly Chronicle HTML message from _compute_weekly_summary()."""
    from common.pay_stats import PayTipStats, format_pay_stats_html

    def _int_sp(val: Any) -> str:
        return f"{int(val or 0):,}".replace(",", " ")

    date_range = html.escape(str(summary.get("date_range_msk") or "7д МСК"))
    p7 = _int_sp(summary.get("posts_7d"))
    dp = float(summary.get("delta_posts") or 0.0)
    u7 = int(summary.get("uniq_7d") or 0)
    du = float(summary.get("delta_wau") or 0.0)
    boards_list = summary.get("top_boards") or []
    boards_txt = " · ".join(f"/{html.escape(str(b))}/ <b>{_int_sp(n)}</b>" for b, n in boards_list) if boards_list else "—"
    authors_list = summary.get("top_authors") or []
    authors_txt = (
        " · ".join(f"<b>{html.escape(str(lbl))}</b> ({_int_sp(cnt)})" for lbl, cnt in authors_list)
        if authors_list
        else "—"
    )
    peak_txt = html.escape(str(summary.get("peak_slot_str") or "—"))
    rec_txt = html.escape(str(summary.get("record_day_str") or "—"))

    h_rx = int(summary.get("human_rx_7d") or 0)
    h_pos = int(summary.get("human_pos_7d") or 0)
    h_neg = int(summary.get("human_neg_7d") or 0)
    m_rx = int(summary.get("mimic_rx_7d") or 0)
    baza_pct = float(summary.get("baza_pct") or 0.0)
    toxic_pct = float(summary.get("toxic_pct") or 0.0)
    tw_clean = summary.get("top_words_clean") or summary.get("top_words") or []
    words_txt = ", ".join(f"<code>{html.escape(str(w))}</code>" for w in tw_clean[:4]) if tw_clean else "—"

    iso_set = set(summary.get("isolated_uids") or ())
    pay_obj = summary.get("pay_stats")
    if not isinstance(pay_obj, PayTipStats):
        pay_obj = PayTipStats()
    pay_block = format_pay_stats_html(
        pay_obj,
        isolated_user_ids=iso_set,
        mask_fn=lambda uid: f"Анон [{get_anon_id(uid, stream='ru')}]",
        heading="💸 <b>Меценаты недели (/pay):</b>",
        always_nudge=True,
    )

    mint_7d = float(summary.get("mint_7d") or 0.0)
    burn_7d = float(summary.get("burn_7d") or 0.0)
    net_delta = mint_7d - burn_7d
    abu_fund = float(summary.get("abu_fund") or 0.0)
    cas_vol = float(summary.get("casino_vol_7d") or 0.0)
    cas_cnt = int(summary.get("casino_cnt_7d") or 0)
    bnk_cnt = int(summary.get("bank_cnt_7d") or 0)
    auc_7d = int(summary.get("auctions_7d") or 0)
    mkt_7d = int(summary.get("market_7d") or 0)
    drops_7d = int(summary.get("drops_7d") or 0)
    drops_vol = float(summary.get("drops_vol") or 0.0)

    rob_cnt = int(summary.get("rob_cnt_7d") or 0)
    rob_vol = float(summary.get("rob_vol_7d") or 0.0)
    vm_7d = int(summary.get("votemutes_7d") or 0)
    c_bet = int(summary.get("court_bets_7d") or 0)
    b_stk = int(summary.get("bet_stakes_7d") or 0)
    rr_cnt = int(summary.get("rr_pvp_7d") or 0)

    voices_7d = int(summary.get("voices_7d") or 0)
    music_7d = int(summary.get("music_roasts_7d") or 0)
    digests_7d = int(summary.get("digests_7d") or 0)

    delta_sign = "+" if net_delta >= 0 else "−"
    text = (
        f"📰 <b>ВОСКРЕСНАЯ ХРОНИКА ТГАЧ | {date_range}</b>\n"
        f"<i>40 графиков выше — а здесь вся неделя одним связным разбором (только открытые живые профили).</i>\n\n"
        f"⚡ <b>Пульс и доски</b>\n"
        f"• Постов: <b>{p7}</b> (<b>{dp:+.1f}%</b> к пред. неделе) · Авторов: <b>{u7}</b> (<b>{du:+.1f}%</b>)\n"
        f"• Доски: {boards_txt}\n"
        f"• Топ открытых: {authors_txt}\n"
        f"• Пик: <code>{peak_txt}</code> · Рекордный день: <code>{rec_txt}</code>\n\n"
        f"🔥 <b>Реакции и лексикон</b>\n"
        f"• Живые реакции: <b>{_int_sp(h_rx)}</b> (База {baza_pct:.0f}%: +{h_pos} / −{h_neg}) · мимики отдельно: {_int_sp(m_rx)}\n"
        f"• Слова недели: {words_txt} · доля мата: <b>{toxic_pct:.1f}%</b>\n\n"
        f"{pay_block}\n\n"
        f"💰 <b>Экономика и Фонд Абу</b>\n"
        f"• Эмиссия: <b>+{_fmt_num(mint_7d)} ₪</b> · Сжигание: <b>−{_fmt_num(burn_7d)} ₪</b> (дельта {delta_sign}{_fmt_num(abs(net_delta))} ₪)\n"
        f"• Яхта Абу: <b>{_fmt_num(abu_fund)} ₪</b> · Казино: {_fmt_num(cas_vol)} ₪ ({cas_cnt}) · Банк: {bnk_cnt}\n"
        f"• Аукционы: <b>{auc_7d}</b> · Барахолка <code>/market</code>: <b>{mkt_7d}</b> · Дропы: <b>{drops_7d}</b> ({_fmt_num(drops_vol)} ₪)\n\n"
        f"⚔️ <b>Разборки, суды и арена</b>\n"
        f"• Грабежи <code>/rob</code>: <b>{rob_cnt}</b> ({_fmt_num(rob_vol)} ₪) · Вотумы: <b>{vm_7d}</b>\n"
        f"• Ставки <code>/court</code>: <b>{c_bet}</b> · <code>/bet</code>: <b>{b_stk}</b> · Рулетка <code>/duel_rr</code>: <b>{rr_cnt}</b>\n\n"
        f"🧠 <b>ИИ-каст и выпуски</b>\n"
        f"• Расшифровано войсов: <b>{voices_7d}</b> · Муз-роастов: <b>{music_7d}</b> · Дайджестов суток: <b>{digests_7d}</b>\n\n"
        f"<i>Живой пульс в любой момент: /stats_hub · Наградить автора: реплай /pay 500 · "
        f"Движ: /market, /auction, /court, /bet, /battle, /work.</i>"
    )
    if len(text) > 3950:
        text = text[:3900].rstrip() + "…"
    return text


def _generate_chart_40(
    cached_posts: list[CachedPost],
    c: sqlite3.Cursor,
    images,
    privacy: StatsPrivacyContext,
    summary: Optional[dict[str, Any]] = None,
):
    """Flagship Weekly Summary & Hall of Fame poster — privacy-clean, rich 7d facts incl. /pay tips."""
    import textwrap as _tw

    snap = summary if isinstance(summary, dict) else _compute_weekly_summary(cached_posts, c, privacy)
    posts_7d = int(snap["posts_7d"])
    delta_posts = float(snap["delta_posts"])
    uniq_7d = int(snap["uniq_7d"])
    delta_wau = float(snap["delta_wau"])
    top_label = str(snap["top_label"])
    top_cnt = int(snap["top_cnt"])
    baza_pct = float(snap["baza_pct"])
    toxic_pct = float(snap["toxic_pct"])
    top_words = snap["top_words"]
    burn_7d = float(snap["burn_7d"])
    mint_7d = float(snap["mint_7d"])
    arena_events = int(snap["arena_events"])
    drops_7d = int(snap["drops_7d"])
    drops_vol = float(snap["drops_vol"])
    votemutes_7d = int(snap["votemutes_7d"])
    record_day_str = str(snap["record_day_str"])
    pay_stats = snap["pay_stats"]
    pay_cnt = int(pay_stats.transfer_count)
    pay_vol = float(pay_stats.total_volume)
    pay_top_sender = (
        format_public_author(pay_stats.top_sender_id, privacy, compact=True)
        if pay_stats.top_sender_id
        else "—"
    )
    pay_top_amt = float(pay_stats.top_sender_amount or 0.0)

    facts = {
        "posts_7d": posts_7d,
        "posts_delta_pct": round(delta_posts, 1),
        "active_public_authors_7d": uniq_7d,
        "authors_delta_pct": round(delta_wau, 1),
        "top_public_author": top_label,
        "top_public_posts": top_cnt,
        "peak_hour_msk": snap["peak_slot_str"],
        "human_base_reaction_pct": baza_pct,
        "swear_pct": toxic_pct,
        "burned_7d_shekels": int(burn_7d),
        "minted_7d_shekels": int(mint_7d),
        "pay_transfers_7d": pay_cnt,
        "pay_volume_7d_shekels": int(pay_vol),
        "pay_top_donor": pay_top_sender if pay_cnt > 0 else None,
        "arena_events_7d": arena_events,
        "votemutes_7d": votemutes_7d,
        "auctions_7d": int(snap["auctions_7d"]),
        "market_7d": int(snap["market_7d"]),
        "drops_claimed_7d": drops_7d,
        "voices_7d": int(snap["voices_7d"]),
        "music_roasts_7d": int(snap["music_roasts_7d"]),
        "top_words": top_words[:3],
    }

    narrative = _generate_digest_narrative(facts, wall_budget_sec=35.0)
    if not narrative:
        posts_7d_str = f"{posts_7d:,}".replace(",", " ")
        clean_words = snap["top_words_clean"]
        word_note = f"В лексиконе недели выделялось слово «{clean_words[0]}»," if clean_words else "Обсуждения недели держали ровный темп,"
        pay_note = (
            f" через /pay аноны перекинули друг другу {_fmt_num(pay_vol)} ₪ ({pay_cnt} пер.),"
            if pay_cnt > 0
            else ""
        )
        top_cnt_fmt = f"{top_cnt:,}".replace(",", " ")
        narrative = (
            f"За 7 дней борда выдала {posts_7d_str} постов ({delta_posts:+.1f}% к прошлой неделе) силами {uniq_7d} публичных авторов. "
            f"Лидер открытых — {top_label} ({top_cnt_fmt} пст),{pay_note} в фонде Абу сгорело {_fmt_num(burn_7d)} ₪ при эмиссии {_fmt_num(mint_7d)} ₪. "
            f"{word_note} доля мата держалась на отметке {toxic_pct:.1f}%."
        )

    wrapped = _tw.fill(narrative, width=68)

    fig = _make_fig(1080, 860)
    ax = fig.add_axes([0.04, 0.05, 0.92, 0.81])
    ax.set_facecolor(THEME_BG)
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis('off')

    # Top row: 4 KPI pills
    kpis = [
        ("Постов (7д)", f"{posts_7d:,}".replace(",", " ") + f" ({delta_posts:+.0f}%)", ACCENT_CYAN),
        ("Авторы (7д)", f"{uniq_7d} ({delta_wau:+.0f}%)", ACCENT_BLUE),
        ("База (живые)", f"{baza_pct:.0f}%", ACCENT_MINT),
        ("Сожжено (7д)", f"{_fmt_num(burn_7d)} ₪", ACCENT_AMBER),
    ]
    for i, (lbl, val, col) in enumerate(kpis):
        x0 = i * 0.256
        ax.add_patch(FancyBboxPatch((x0, 0.81), 0.232, 0.16, boxstyle='round,pad=0.0,rounding_size=0.03',
                                    facecolor=THEME_CARD, edgecolor=col, linewidth=1.4, transform=ax.transAxes, clip_on=False))
        ax.text(x0 + 0.116, 0.92, lbl, ha='center', va='center', fontsize=8.8, color=TEXT_MUTED, transform=ax.transAxes)
        ax.text(x0 + 0.116, 0.855, val, ha='center', va='center', fontsize=11.6, fontweight='bold', color=col, transform=ax.transAxes)

    # Narrative card
    ax.add_patch(FancyBboxPatch((0.0, 0.40), 1.0, 0.35, boxstyle='round,pad=0.0,rounding_size=0.03',
                                facecolor=THEME_CARD, edgecolor=THEME_BORDER, linewidth=1.3, transform=ax.transAxes, clip_on=False))
    ax.text(0.035, 0.70, "РЕДАКЦИОННАЯ СВОДКА НЕДЕЛИ", fontsize=9.2, fontweight='bold', color=ACCENT_AMBER, transform=ax.transAxes, ha='left', va='top')
    ax.text(0.035, 0.545, wrapped, fontsize=11.4, color=TEXT_MAIN, transform=ax.transAxes, ha='left', va='center', linespacing=1.55)

    # Bottom Hall of Fame: 2 crisp rows x 3 cards (incl. /pay donors!)
    top_cnt_str = f"{top_cnt:,}".replace(",", " ")
    hof_cards = [
        ("Рекордный день", record_day_str, TEXT_MAIN),
        ("Лидер открытых", f"{top_label} ({top_cnt_str} пст)", ACCENT_CYAN),
        ("Меценат /pay (7д)", f"{pay_top_sender} ({_fmt_num(pay_top_amt)} ₪)" if pay_cnt > 0 else "пока 0 переводов", ACCENT_MINT),
        ("Переводы /pay (7д)", f"{pay_cnt} пер. / {_fmt_num(pay_vol)} ₪" if pay_cnt > 0 else "кинь /pay 500!", ACCENT_AMBER),
        ("Чеки и дропы (7д)", f"{drops_7d} шт / {_fmt_num(drops_vol)} ₪", ACCENT_BLUE),
        ("Арена и вотумы (7д)", f"{arena_events} соб. / {votemutes_7d} вотум.", ACCENT_VIOLET),
    ]
    for idx, (lbl, val, col) in enumerate(hof_cards):
        row = idx // 3
        col_i = idx % 3
        x0 = col_i * 0.342
        y0 = 0.19 if row == 0 else 0.02
        ax.add_patch(FancyBboxPatch((x0, y0), 0.316, 0.14, boxstyle='round,pad=0.0,rounding_size=0.025',
                                    facecolor='#0f1520', edgecolor=THEME_BORDER, linewidth=1.1, transform=ax.transAxes, clip_on=False))
        ax.text(x0 + 0.158, y0 + 0.095, lbl, ha='center', va='center', fontsize=8.4, color=TEXT_MUTED, transform=ax.transAxes)
        ax.text(x0 + 0.158, y0 + 0.042, val, ha='center', va='center', fontsize=9.6, fontweight='bold', color=col, transform=ax.transAxes)

    _style_header(
        fig,
        "40. Итоги недели и доска рекордов",
        "Сводка 7 дней (МСК)  •  Только открытые профили  •  /pay, арена, экономика и активность",
        accent=ACCENT_CYAN,
        footer_extra="Воскресная хроника ТГАЧ",
    )
    save_chart(images, '40_ai_digest.png', fig=fig)


# ---------------------------------------------------------------------------
# Entry Point (single shared DB connection + single 30d post cache!)
# ---------------------------------------------------------------------------
def generate_all_charts_with_summary() -> tuple[list[tuple[str, io.BytesIO]], dict[str, Any], str]:
    """Generates all 40 weekly charts + unified summary dict + Sunday Chronicle HTML in one read-only pass."""
    with matplotlib_guard():
        apply_dark_theme()
        return _generate_all_charts_locked()


def generate_all_charts():
    """Generates all 40 weekly charts using a single read-only DB connection and cache."""
    images, _summary, _chronicle = generate_all_charts_with_summary()
    return images


def _generate_all_charts_locked() -> tuple[list[tuple[str, io.BytesIO]], dict[str, Any], str]:
    thirty_days_ago = time.time() - (30 * 24 * 3600)
    images: list[tuple[str, io.BytesIO]] = []
    summary: dict[str, Any] = {}
    chronicle_text = ""

    with contextlib.closing(connect_stats_db()) as conn:
        conn.row_factory = dict_factory
        privacy = load_stats_privacy_context(conn)
        with contextlib.closing(conn.cursor()) as c:
            if not _table_exists(c, "Posts"):
                return images, summary, chronicle_text
            cached_posts = load_30d_posts_cache(c, thirty_days_ago, privacy)
            edges_data = _compute_reply_edges(cached_posts, c, thirty_days_ago, privacy)
            try:
                summary = _compute_weekly_summary(cached_posts, c, privacy)
                chronicle_text = build_weekly_chronicle_text(summary)
            except Exception as exc:
                _CHART_LOGGER.warning("Error computing weekly summary: %s", exc)
                summary = {}
                chronicle_text = ""

            steps: tuple[tuple[str, Callable[[], None]], ...] = (
                ("1", lambda: _generate_chart_1(thirty_days_ago, c, images, privacy)),
                ("2", lambda: _generate_chart_2(c, images, privacy)),
                ("3", lambda: _generate_chart_3(cached_posts, images)),
                ("4", lambda: _generate_chart_4(thirty_days_ago, c, images, privacy)),
                ("5", lambda: _generate_chart_5(thirty_days_ago, c, images, privacy)),
                ("6", lambda: _generate_chart_6(cached_posts, images)),
                ("7", lambda: _generate_chart_7(cached_posts, images, privacy)),
                ("8", lambda: _generate_chart_8(cached_posts, images)),
                ("9", lambda: _generate_chart_9(thirty_days_ago, c, images, privacy)),
                ("10", lambda: _generate_chart_10(thirty_days_ago, c, images, privacy)),
                ("11", lambda: _generate_chart_11(edges_data, images, privacy)),
                ("12", lambda: _generate_chart_12(edges_data, images, privacy)),
                ("13", lambda: _generate_chart_13(edges_data, images, privacy)),
                ("14", lambda: _generate_chart_14(cached_posts, images)),
                ("15", lambda: _generate_chart_15(cached_posts, images, privacy)),
                ("16", lambda: _generate_chart_16(cached_posts, images, privacy)),
                ("17", lambda: _generate_chart_17(cached_posts, images)),
                ("18", lambda: _generate_chart_18(cached_posts, images, privacy)),
                ("19", lambda: _generate_chart_19(thirty_days_ago, c, images, privacy)),
                ("20", lambda: _generate_chart_20(c, images, privacy)),
                ("21", lambda: _generate_chart_21(c, images, privacy)),
                ("22", lambda: _generate_chart_22(c, images, privacy)),
                ("23", lambda: _generate_chart_23(c, images, privacy)),
                ("24", lambda: _generate_chart_24(c, images, privacy)),
                ("25", lambda: _generate_chart_25(c, images, privacy)),
                ("26", lambda: _generate_chart_26(cached_posts, images)),
                ("27", lambda: _generate_chart_27(c, images, privacy)),
                ("28", lambda: _generate_chart_28(cached_posts, images)),
                ("29", lambda: _generate_chart_29(thirty_days_ago, c, images, privacy)),
                ("30", lambda: _generate_chart_30(c, images, privacy)),
                ("31", lambda: _generate_chart_31(c, images, privacy)),
                ("32", lambda: _generate_chart_32(c, images, privacy)),
                ("33", lambda: _generate_chart_33(c, images, privacy)),
                ("34", lambda: _generate_chart_34(c, images, privacy)),
                ("35", lambda: _generate_chart_35(c, images, privacy)),
                ("36", lambda: _generate_chart_36(cached_posts, images, privacy)),
                ("37", lambda: _generate_chart_37(cached_posts, thirty_days_ago, c, images, privacy)),
                ("38", lambda: _generate_chart_38(cached_posts, images)),
                ("39", lambda: _generate_chart_39(thirty_days_ago, c, images)),
                ("40", lambda: _generate_chart_40(cached_posts, c, images, privacy, summary=summary or None)),
            )
            for label, fn in steps:
                try:
                    fn()
                except Exception as exc:
                    _CHART_LOGGER.warning("Error generating chart %s: %s", label, exc)
                    plt.close('all')

    return images, summary, chronicle_text


def fetch_user_stats_data(user_id: int, board_id: str) -> dict:
    from collections import Counter
    from datetime import datetime

    with contextlib.closing(connect_stats_db()) as conn:
        with contextlib.closing(conn.cursor()) as c:

            # 1. Fetch user profile scoped to current board & global isolation check
            c.execute(
                "SELECT SUM(CASE WHEN board_id = ? THEN balance END), "
                "MAX(CASE WHEN board_id = ? THEN role END), "
                "MIN(CASE WHEN board_id = ? THEN created_at END), "
                "MAX(CASE WHEN board_id = ? THEN custom_prefix END), "
                "MAX(CASE WHEN board_id = ? THEN active_items END), "
                "MAX(COALESCE(is_isolated, 0)) "
                "FROM Users WHERE user_id = ?",
                (board_id, board_id, board_id, board_id, board_id, user_id),
            )
            profile = c.fetchone()

            is_isolated = bool(profile[5]) if (profile and len(profile) > 5 and profile[5]) else False
            if is_isolated:
                return {
                    'balance': 0.0,
                    'role': 'user',
                    'created_at': time.time(),
                    'custom_prefix': None,
                    'posts_count': 0,
                    'rx_received': 0,
                    'rx_given': 0,
                    'mutes_count': 0,
                    'rank': 1,
                    'total_users': 1,
                    'cringe_factor': 0,
                    'fav_board': board_id,
                    'chronotype': 'Скрыто (самоизоляция)',
                    'post_style': 'Скрыто',
                    'avg_len': 0,
                    'approval_pct': 0,
                    'badges': ['Самоизоляция'],
                    'active_items': {},
                    'duel_wins': 0,
                    'duel_losses': 0,
                    'gear_defense': 0,
                    'gear_toxicity': 0,
                    'gear_charisma': 0,
                    'gear_luck': 0,
                    'is_isolated': True,
                }

            if profile and profile[0] is not None:
                balance = _safe_float(profile[0], default=0.0)
                role = profile[1] or 'user'
                created_at = _safe_float(profile[2], default=time.time())
                custom_prefix = profile[3]
                active_items_str = profile[4] or '{}'
            else:
                balance, role, created_at, custom_prefix, active_items_str = 0.0, 'user', time.time(), None, '{}'

            try:
                active_items = json.loads(active_items_str) if active_items_str else {}
            except Exception:
                active_items = {}
            if not isinstance(active_items, dict):
                active_items = {}

            # 2. Fetch user posts scoped to current board (exclude shadow posts & cross-board spying)
            c.execute(
                "SELECT post_num, timestamp, board_id, content FROM Posts "
                "WHERE author_id = ? AND board_id = ? AND IFNULL(is_shadow, 0) = 0",
                (user_id, board_id),
            )
            posts = c.fetchall()
            posts_count = len(posts)

            board_counter = Counter()
            hour_counter = Counter()
            total_len = 0
            rx_received = 0
            pos_rx = 0
            neg_rx = 0

            for pnum, ts, b_id, content_raw in posts:
                board_counter[b_id] += 1
                if ts:
                    try:
                        dt = datetime.fromtimestamp(ts, MSK_TZ)
                        hour_counter[dt.hour] += 1
                    except Exception:
                        pass

                if content_raw:
                    try:
                        d = json.loads(content_raw)
                        text = d.get('text', '') or d.get('caption', '')
                        total_len += len(text)
                        users_rx = d.get('reactions', {}).get('users', {})
                        for r_uid, emojis in users_rx.items():
                            for em in emojis:
                                rx_received += 1
                                if em in ['👎', '🤡', '💩', '🤮', '😱', 'сажа']:
                                    neg_rx += 1
                                else:
                                    pos_rx += 1
                    except Exception:
                        pass

            # 3. Reactions given by user (scoped to current board)
            user_str = f'"{user_id}"'
            c.execute(
                "SELECT content FROM Posts WHERE board_id = ? AND IFNULL(is_shadow, 0) = 0 AND content LIKE ?",
                (board_id, f'%{user_str}%'),
            )
            rx_given_posts = c.fetchall()
            rx_given = 0
            for p in rx_given_posts:
                try:
                    d = json.loads(p[0])
                    user_emojis = d.get('reactions', {}).get('users', {}).get(str(user_id), [])
                    rx_given += len(user_emojis)
                except Exception:
                    pass

            # 4. Count mutes on this board
            c.execute("SELECT COUNT(*) FROM Mutes WHERE user_id = ? AND board_id = ?", (user_id, board_id))
            mutes_count = c.fetchone()[0]

            # 5. Rank among all posters on this board
            c.execute("""
                SELECT author_id, COUNT(*) as cnt 
                FROM Posts 
                WHERE board_id = ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0 
                GROUP BY author_id 
                ORDER BY cnt DESC
            """, (board_id,))
            board_posters = [r[0] for r in c.fetchall()]
            try:
                rank = board_posters.index(user_id) + 1
            except ValueError:
                rank = len(board_posters) + 1
            total_users = max(len(board_posters), 1)

            # 6. Chronotype & Fav Board (keep scoped to current board to prevent cross-board spying)
            fav_board = board_id
            peak_hour = hour_counter.most_common(1)[0][0] if hour_counter else 22
            if 0 <= peak_hour < 6:
                chronotype = f"Ночной сыч ({peak_hour:02d}:00)"
            elif 6 <= peak_hour < 12:
                chronotype = f"Утренний анон ({peak_hour:02d}:00)"
            elif 12 <= peak_hour < 18:
                chronotype = f"Дневной щитпостер ({peak_hour:02d}:00)"
            else:
                chronotype = f"Вечерний подпивас ({peak_hour:02d}:00)"

            # 7. Post style / Verbosity
            avg_len = total_len // max(1, posts_count)
            if avg_len < 35:
                post_style = "Лаконичный щитпост"
            elif avg_len < 120:
                post_style = "Базовые мысли"
            else:
                post_style = "Пасты и лонгриды"

            # 8. Dynamic Cringe Factor (%) & Approval
            approval_pct = int(round((pos_rx / max(1, rx_received)) * 100)) if rx_received > 0 else 85
            if rx_received > 0:
                cringe_factor = int(round((neg_rx / rx_received) * 100))
                cringe_factor = min(100, cringe_factor + mutes_count * 5)
            else:
                cringe_factor = (user_id * 17 + posts_count * 3) % 45 + (mutes_count * 10)
                cringe_factor = min(100, max(0, cringe_factor))

            # 8.5 Duel statistics
            try:
                c.execute("""
                    SELECT 
                        SUM(CASE WHEN amount > 0 THEN 1 ELSE 0 END),
                        SUM(CASE WHEN amount < 0 THEN 1 ELSE 0 END)
                    FROM UserTransactions 
                    WHERE user_id = ? AND type = 'duel'
                """, (user_id,))
                d_row = c.fetchone()
                duel_wins = int(d_row[0] or 0) if d_row else 0
                duel_losses = int(d_row[1] or 0) if d_row else 0
            except Exception:
                duel_wins, duel_losses = 0, 0

            # 9. Badges
            badges = []
            if posts_count >= 5000:
                badges.append("Легенда")
            elif posts_count >= 500:
                badges.append("Сыч-ветеран")
            elif posts_count >= 50:
                badges.append("Активист")
            else:
                badges.append("Ньюфаг")

            if pos_rx >= 500 or approval_pct >= 85 and rx_received >= 20:
                badges.append("Базовик")
            if mutes_count >= 5:
                badges.append("Рецидивист")
            elif mutes_count == 0 and posts_count > 100:
                badges.append("Чист перед законом")

            if balance >= 500:
                badges.append("Олигарх")
            elif balance < 15 and posts_count > 50:
                badges.append("Нищук")

            if duel_wins >= 10:
                badges.append("Дуэлянт")
            elif duel_wins >= 1:
                badges.append("Гладиатор")

            now_ts = int(time.time())
            from wardrobe_engine import get_wardrobe_total_stats, get_equipped_gear
            w_stats = get_wardrobe_total_stats(active_items, current_time=now_ts)
            eq_items = get_equipped_gear(active_items, current_time=now_ts)
            head_active_id = eq_items["head"]["id"] if (eq_items.get("head") and not eq_items["head"].get("is_broken")) else None
            face_active_id = eq_items["face"]["id"] if (eq_items.get("face") and not eq_items["face"].get("is_broken")) else None
            gear_def = _safe_int(w_stats.get("total_defense", 0))
            gear_tox = _safe_int(w_stats.get("total_toxicity", 0))
            tips_mult = _safe_float(w_stats.get("tips_mult"), 1.0)
            gear_cha = int(round((tips_mult - 1.0) * 100)) + (10 if w_stats.get("active_set_name") else 0)
            gear_luck = _safe_int(w_stats.get("casino_bonus_pct", 0)) + int(round(_safe_float(w_stats.get("lootbox_flat_chance"), 0.0) * 100))

            if gear_def >= 20 or _safe_float(active_items.get("reflect_shield_until")) > now_ts:
                badges.append("Под щитом")
            if _safe_float(active_items.get("tinfoil_hat")) > now_ts or head_active_id in ("hat_tinfoil", "hat_golden_foil"):
                badges.append("В фольге")
            if active_items.get("shit_gun"):
                badges.append("С говном")
            if face_active_id == "face_monocle" or active_items.get("monocle") or head_active_id == "hat_golden_crown":
                if "Олигарх" not in badges:
                    badges.append("Олигарх")
            if head_active_id == "hat_crown":
                if "Легенда" not in badges:
                    badges.append("Легенда")

            return {
                'balance': balance or 0.0,
                'role': role or 'user',
                'created_at': created_at,
                'custom_prefix': custom_prefix,
                'posts_count': posts_count,
                'rx_received': rx_received,
                'rx_given': rx_given,
                'mutes_count': mutes_count,
                'rank': rank,
                'total_users': total_users,
                'cringe_factor': cringe_factor,
                'fav_board': fav_board,
                'chronotype': chronotype,
                'post_style': post_style,
                'avg_len': avg_len,
                'approval_pct': approval_pct,
                'badges': badges[:4],
                'active_items': active_items,
                'duel_wins': duel_wins,
                'duel_losses': duel_losses,
                'gear_defense': gear_def,
                'gear_toxicity': gear_tox,
                'gear_charisma': gear_cha,
                'gear_luck': gear_luck
            }


def _get_role_name(role: str) -> str:
    return {
        'admin': 'Админ',
        'mod': 'Модератор',
        'janitor': 'Дворник',
        'user': 'Анон'
    }.get(role, 'Анон')

def _get_slang_comment(posts_count: int, rank: int, balance: float) -> str:
    if posts_count == 0:
        return "Ньюфаг детектед. Иди читай правила борды, анон."
    elif rank <= 3:
        return "ОП-хуй и бог тредов! База сертифицирована, сычи падают ниц."
    elif posts_count > 300:
        return "Почетный Сыч борды. Запах подпиваса и базированных мыслей за версту."
    elif balance < 10:
        return "Нищук детектед. Проиграл все коины в рулетку или забанен за сажу."
    else:
        return "Обычный сыч. Бамп в тред, сажу в комменты."

@dataclass
class UserStatsCardData:
    user_id: int = 0
    board_id: str = "b"
    schizo_name: str = "Анон"
    role_name: str = "Аноним"
    custom_prefix: str = ""
    role: str = "anon"
    posts_count: int = 0
    rx_received: int = 0
    rx_given: int = 0
    mutes_count: int = 0
    balance: float = 0.0
    cringe_factor: int = 0
    rank: int = 0
    total_users: int = 0
    slang_comment: str = ""
    fav_board: str = "b"
    chronotype: str = "Ночной сыч"
    post_style: str = "Базовые мысли"
    avg_len: int = 50
    approval_pct: int = 85
    badges: list = None
    active_items: dict = None
    avatar_file_id: str | None = None
    duel_wins: int = 0
    duel_losses: int = 0
    gear_defense: int = 0
    gear_toxicity: int = 0
    gear_charisma: int = 0
    gear_luck: int = 0



def _safe_float(val, default: float = 0.0) -> float:
    """Safely converts numeric values/mocks/strings to finite float without raising TypeError/ValueError."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        num = float(val)
        return default if (math.isnan(num) or math.isinf(num)) else num
    if isinstance(val, str):
        try:
            num = float(val.strip())
            return default if (math.isnan(num) or math.isinf(num)) else num
        except (ValueError, TypeError):
            return default
    return default


def _safe_int(val, default: int = 0) -> int:
    """Safely converts numeric values/mocks/strings to int without raising TypeError/ValueError."""
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        if math.isnan(val) or math.isinf(val):
            return default
        return int(val)
    if isinstance(val, str):
        try:
            num = float(val.strip())
            if math.isnan(num) or math.isinf(num):
                return default
            return int(num)
        except (ValueError, TypeError):
            return default
    return default


def _clean_singleline(val) -> str:
    if val is None:
        return ""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(val)).strip()


def _signed_int_str(val: int, suffix: str = "") -> str:
    return f"+{val}{suffix}" if val > 0 else f"{val}{suffix}"


def _format_text_report(data: UserStatsCardData) -> str:
    wardrobe_line = "🎽 <b>Экипировка:</b> (Ничего не надето, надеть: /wardrobe)"
    wardrobe_line_compact = wardrobe_line
    set_line = ""
    set_line_compact = ""
    gear_stats_line = ""
    gear_stats_line_compact = ""
    if data.active_items:
        try:
            from wardrobe_engine import (
                get_wardrobe_total_stats,
                get_equipped_gear,
                get_expired_equipped_gear,
                get_active_set_bonuses,
                get_wardrobe_set_progress,
                format_toxicity_combat_effect,
            )
            stats = get_wardrobe_total_stats(data.active_items) or {}
            eq = get_equipped_gear(data.active_items)
            expired_eq = get_expired_equipped_gear(data.active_items)
            slot_icons = {"head": "🎩", "torso": "🧥", "face": "🎭", "feet": "👟"}
            eq_parts = []
            eq_parts_compact = []
            for slot in ("head", "torso", "face", "feet"):
                it = eq.get(slot)
                icon = slot_icons.get(slot, "🎽")
                if it:
                    it_name = html.escape(_clean_singleline(it["name"]))
                    it_id = html.escape(_clean_singleline(it["id"]))
                    if it.get("is_broken") or it.get("broken"):
                        eq_parts.append(f"{icon} [{it_name} 💔 СЛОМАНО -> /repair {it_id}]")
                        eq_parts_compact.append(f"{icon} [{it_name} 💔 /repair {it_id}]")
                    else:
                        eq_parts.append(f"{icon} [{it_name}]")
                        eq_parts_compact.append(f"{icon} [{it_name}]")
                else:
                    exp_it = expired_eq.get(slot)
                    if exp_it:
                        exp_name = html.escape(_clean_singleline(exp_it["name"]))
                        if exp_it.get("missing_ttl"):
                            eq_parts.append(f"{icon} [{exp_name} ⏳ НЕТ TTL]")
                            eq_parts_compact.append(f"{icon} [{exp_name} ⏳]")
                        else:
                            eq_parts.append(f"{icon} [{exp_name} ⌛ ПРОСРОЧЕНО]")
                            eq_parts_compact.append(f"{icon} [{exp_name} ⌛]")
            if eq_parts:
                wardrobe_line = f"🎽 <b>Экипировка:</b> {' '.join(eq_parts)}"
                wardrobe_line_compact = f"🎽 <b>Экипировка:</b> {' '.join(eq_parts_compact)}"
            if stats.get("active_set_name"):
                set_name = html.escape(_clean_singleline(stats["active_set_name"]))
                set_icon = _clean_singleline(stats.get("compact_post_icon", "") or "")
                prefix_icon = "" if (set_icon and set_name.startswith(set_icon)) else (f"{set_icon} " if set_icon else "")
                set_desc = html.escape(_clean_singleline(stats.get("active_set_desc", "")))
                set_line = f"\n✨ <b>Сет:</b> {prefix_icon}{set_name} ({set_desc})"
                active_sets = get_active_set_bonuses(data.active_items)
                raw_short = (active_sets[0].get("short_desc") if active_sets else None) or stats.get("active_set_desc", "")
                short_desc = html.escape(_clean_singleline(raw_short))
                set_line_compact = f"\n✨ <b>Сет:</b> {prefix_icon}{set_name} ({short_desc})"
            else:
                progress = get_wardrobe_set_progress(data.active_items)
                if progress:
                    p = progress[0]
                    p_name = html.escape(_clean_singleline(p["name"]))
                    p_hint = html.escape(_clean_singleline(p["short_hint"]))
                    set_line = f"\n🧩 <b>Прогресс сета:</b> {p['have']}/{p['total']} вещей до сета {p_name} ({p_hint})"
                    set_line_compact = set_line

            gear_def = _safe_int(stats.get("total_defense"), _safe_int(data.gear_defense))
            gear_tox = _safe_int(stats.get("total_toxicity"), _safe_int(data.gear_toxicity))
            tips_mult = _safe_float(stats.get("tips_mult"), 1.0)
            gear_cha = int(round((tips_mult - 1.0) * 100)) + (10 if stats.get("active_set_name") else 0)
            data_cha = _safe_int(data.gear_charisma)
            if data_cha:
                gear_cha = max(gear_cha, data_cha)
            gear_luck = _safe_int(stats.get("casino_bonus_pct")) + int(round(_safe_float(stats.get("lootbox_flat_chance"), 0.0) * 100))
            data_luck = _safe_int(data.gear_luck)
            if data_luck:
                gear_luck = max(gear_luck, data_luck)

            sign_tox = f"+{gear_tox}" if gear_tox > 0 else str(gear_tox)
            sign_cha = f"+{gear_cha}%" if gear_cha > 0 else f"{gear_cha}%"
            sign_luck = f"+{gear_luck}%" if gear_luck > 0 else f"{gear_luck}%"
            sign_def = f"+{gear_def}" if gear_def > 0 else str(gear_def)

            tox_label = f"{sign_tox} ({format_toxicity_combat_effect(gear_tox, compact=True)})" if gear_tox > 0 else sign_tox
            imm_parts = []
            if stats.get("laxative_immunity"):
                head_it = eq.get("head")
                if head_it and head_it.get("id") == "hat_cyber_ushanka" and not (head_it.get("is_broken") or head_it.get("broken")):
                    imm_parts.append("🚽 иммун /curse (Кибер-Ушанка)")
                else:
                    imm_parts.append("🚽 иммун /curse")
            if stats.get("shit_immunity"):
                imm_parts.append("💩 иммун /shit")
            if stats.get("schizo_immunity"):
                imm_parts.append("🧠 шиза")
            imm_suffix = f" | 🔰 {' / '.join(imm_parts)}" if imm_parts else ""

            gear_stats_line = (
                f"\n⚔️ <b>Характеристики шмота:</b> 🛡️ Защита: {sign_def} | "
                f"☣️ Токсичность: {tox_label} | 🎭 Харизма: {sign_cha} | 🍀 Удача: {sign_luck}{imm_suffix}"
            )
            gear_stats_line_compact = (
                f"\n⚔️ <b>Характеристики шмота:</b> 🛡️ Защита: {sign_def} | "
                f"☣️ Токсичность: {sign_tox} | 🎭 Харизма: {sign_cha} | 🍀 Удача: {sign_luck}{imm_suffix}"
            )
        except Exception:
            pass

    safe_uid = _safe_int(data.user_id)
    safe_posts = _safe_int(data.posts_count)
    safe_rx_recv = _safe_int(data.rx_received)
    safe_rx_given = _safe_int(data.rx_given)
    safe_approval = _safe_int(data.approval_pct, 85)
    safe_balance = _safe_int(data.balance)
    safe_mutes = _safe_int(data.mutes_count)
    safe_cringe = max(0, min(100, _safe_int(data.cringe_factor)))
    safe_rank = _safe_int(data.rank)
    safe_total_users = _safe_int(data.total_users)

    duel_line = ""
    safe_wins = max(0, _safe_int(data.duel_wins))
    safe_losses = max(0, _safe_int(data.duel_losses))
    total_duels = safe_wins + safe_losses
    if total_duels > 0:
        winrate = int(round((safe_wins / total_duels) * 100))
        duel_line = f"\n⚔️ <b>PvP-Дуэли:</b> {safe_wins}W - {safe_losses}L ({winrate}%)"

    safe_schizo = html.escape(_clean_singleline(data.schizo_name) or "Анон")
    safe_board = html.escape(_clean_singleline(data.board_id) or "b")
    safe_role = html.escape(_clean_singleline(data.role_name) or "Анон")
    safe_prefix = f"({html.escape(_clean_singleline(data.custom_prefix))})" if _clean_singleline(data.custom_prefix) else ""
    safe_chronotype = html.escape(_clean_singleline(data.chronotype) or "Ночной сыч")

    from common.reputation_engine import calculate_user_reputation, format_reputation_badge
    rep_items = data.active_items if isinstance(data.active_items, (dict, str)) else {}
    rep_score = calculate_user_reputation(
        user_id=safe_uid,
        items=rep_items,
        posts_count=safe_posts,
        balance=_safe_float(data.balance, 0.0),
    )
    rep_badge = format_reputation_badge(rep_score, stream="ru")
    rep_line = f"🌟 <b>Репутация:</b> {rep_badge}\n"
    header_stats = (
        f"☘️ <b>Статистика пользователя {safe_schizo}</b> (/{safe_board}/)\n\n"
        f"👤 <b>Статус:</b> {safe_role} {safe_prefix}\n"
        f"{rep_line}"
        f"🏅 <b>Ранг борды:</b> #{safe_rank} из {safe_total_users}\n"
        f"📝 <b>Написано постов:</b> {safe_posts:,}\n"
        f"🎭 <b>Получено реакций:</b> +{safe_rx_recv:,} (Одобрение: {safe_approval}%)\n"
        f"⚡ <b>Поставлено реакций:</b> {safe_rx_given:,}\n"
        f"💰 <b>Баланс:</b> <code>{safe_balance:,} ₪</code>\n"
        f"🔇 <b>Схвачено мутов:</b> {safe_mutes}\n"
        f"🌀 <b>Зашквар-фактор:</b> {safe_cringe}%\n"
        f"🌙 <b>Хронотип:</b> {safe_chronotype}"
        f"{duel_line}\n\n"
    )
    safe_slang = html.escape(_clean_singleline(data.slang_comment or ""))
    footer_full = f"\n\n💬 <i>\"{safe_slang}\"</i>\n💡 <i>Карточка персонажа RPG и гардероб: /avatar</i>"
    footer_min = "\n\n💡 <i>Карточка персонажа RPG и гардероб: /avatar</i>"

    candidates = (
        f"{header_stats}{wardrobe_line}{set_line}{gear_stats_line}{footer_full}",
        f"{header_stats}{wardrobe_line}{set_line_compact}{gear_stats_line}{footer_full}",
        f"{header_stats}{wardrobe_line_compact}{set_line_compact}{gear_stats_line_compact}{footer_full}",
        f"{header_stats}{wardrobe_line_compact}{set_line_compact}{gear_stats_line_compact}{footer_min}",
    )
    res = candidates[-1]
    for cand in candidates:
        if len(cand) <= 1024:
            res = cand
            break

    # STRICT LAW OF ANONYMITY: Ensure raw numerical Telegram user_id never leaks in text report
    if safe_uid > 10000:
        raw_uid_str = str(safe_uid)
        if raw_uid_str in res:
            from common.anon_identity import get_anon_id
            anon_tag = get_anon_id(safe_uid, stream="ru")
            res = res.replace(raw_uid_str, anon_tag)

    from common.text_utils import safe_tg_caption
    return safe_tg_caption(res, max_len=1024)

CARD_THEMES = {
    'cyber': {
        'name': 'Cyber-Anon',
        'bg': (14, 18, 23, 255),
        'card_bg': (20, 26, 34, 255),
        'card_border': (36, 46, 60, 255),
        'border': (36, 46, 62, 255),
        'grid_dot': (26, 34, 46, 255),
        'header_fill': (22, 28, 38, 255),
        'header_border': (48, 62, 82, 255),
        'title_color': (245, 247, 250, 255),
        'subtitle_color': (135, 150, 170, 255),
        'accent_default': (0, 200, 255, 255),
        'accent_primary': (0, 230, 160, 255),
        'bar_color': (0, 210, 150, 255),
        'bar_danger': (255, 65, 85, 255),
        'footer_text': (80, 95, 115, 255),
        'footer_brand': (0, 180, 240, 255)
    },
    'crimson': {
        'name': 'Crimson Blood',
        'bg': (22, 10, 14, 255),
        'card_bg': (30, 14, 20, 255),
        'card_border': (60, 24, 34, 255),
        'border': (70, 25, 36, 255),
        'grid_dot': (40, 18, 26, 255),
        'header_fill': (34, 16, 22, 255),
        'header_border': (80, 30, 44, 255),
        'title_color': (255, 220, 225, 255),
        'subtitle_color': (180, 120, 135, 255),
        'accent_default': (255, 60, 90, 255),
        'accent_primary': (255, 120, 60, 255),
        'bar_color': (255, 60, 90, 255),
        'bar_danger': (255, 30, 60, 255),
        'footer_text': (120, 70, 80, 255),
        'footer_brand': (255, 80, 100, 255)
    },
    'gold': {
        'name': 'Imperial Gold',
        'bg': (20, 17, 12, 255),
        'card_bg': (28, 23, 16, 255),
        'card_border': (65, 52, 32, 255),
        'border': (75, 60, 36, 255),
        'grid_dot': (45, 36, 22, 255),
        'header_fill': (32, 26, 18, 255),
        'header_border': (85, 68, 40, 255),
        'title_color': (255, 245, 220, 255),
        'subtitle_color': (185, 165, 130, 255),
        'accent_default': (255, 200, 50, 255),
        'accent_primary': (230, 175, 40, 255),
        'bar_color': (240, 185, 40, 255),
        'bar_danger': (255, 100, 50, 255),
        'footer_text': (130, 110, 80, 255),
        'footer_brand': (255, 200, 50, 255)
    },
    'anime': {
        'name': 'Kawaii Neon',
        'bg': (18, 14, 26, 255),
        'card_bg': (26, 20, 38, 255),
        'card_border': (58, 42, 85, 255),
        'border': (68, 48, 100, 255),
        'grid_dot': (40, 30, 58, 255),
        'header_fill': (30, 22, 44, 255),
        'header_border': (80, 55, 115, 255),
        'title_color': (255, 235, 250, 255),
        'subtitle_color': (180, 150, 200, 255),
        'accent_default': (255, 110, 190, 255),
        'accent_primary': (180, 130, 255, 255),
        'bar_color': (255, 110, 190, 255),
        'bar_danger': (255, 60, 130, 255),
        'footer_text': (120, 95, 140, 255),
        'footer_brand': (255, 120, 200, 255)
    },
    'matrix': {
        'name': 'Matrix Green',
        'bg': (8, 18, 12, 255),
        'card_bg': (12, 26, 18, 255),
        'card_border': (24, 60, 36, 255),
        'border': (28, 70, 42, 255),
        'grid_dot': (18, 42, 26, 255),
        'header_fill': (14, 30, 20, 255),
        'header_border': (36, 85, 50, 255),
        'title_color': (220, 255, 230, 255),
        'subtitle_color': (120, 185, 140, 255),
        'accent_default': (0, 255, 130, 255),
        'accent_primary': (50, 220, 110, 255),
        'bar_color': (0, 230, 120, 255),
        'bar_danger': (255, 160, 0, 255),
        'footer_text': (60, 120, 80, 255),
        'footer_brand': (0, 230, 120, 255)
    },
    'olddvach': {
        'name': 'Classic /b/',
        'bg': (22, 20, 18, 255),
        'card_bg': (32, 28, 24, 255),
        'card_border': (60, 52, 44, 255),
        'border': (70, 60, 50, 255),
        'grid_dot': (44, 38, 32, 255),
        'header_fill': (36, 32, 28, 255),
        'header_border': (75, 65, 55, 255),
        'title_color': (245, 235, 220, 255),
        'subtitle_color': (170, 155, 140, 255),
        'accent_default': (240, 136, 62, 255),
        'accent_primary': (88, 166, 255, 255),
        'bar_color': (240, 136, 62, 255),
        'bar_danger': (248, 81, 73, 255),
        'footer_text': (120, 110, 100, 255),
        'footer_brand': (240, 136, 62, 255)
    }
}

def generate_user_stats_card(user_id: int, board_id: str, username: str, theme: str = 'auto') -> tuple[io.BytesIO, str]:
    stats_data = fetch_user_stats_data(user_id, board_id)

    schizo_name = "Анон" if stats_data.get("is_isolated") else generate_schizo_name(user_id)
    role_name = _get_role_name(stats_data['role'])
    slang_comment = _get_slang_comment(stats_data['posts_count'], stats_data['rank'], stats_data['balance'])

    card_data = UserStatsCardData(
        user_id=user_id,
        board_id=board_id,
        schizo_name=schizo_name,
        role_name=role_name,
        custom_prefix=stats_data['custom_prefix'],
        role=stats_data['role'],
        posts_count=stats_data['posts_count'],
        rx_received=stats_data['rx_received'],
        rx_given=stats_data['rx_given'],
        mutes_count=stats_data['mutes_count'],
        balance=stats_data['balance'],
        cringe_factor=stats_data['cringe_factor'],
        rank=stats_data['rank'],
        total_users=stats_data['total_users'],
        slang_comment=slang_comment,
        fav_board=stats_data.get('fav_board', board_id),
        chronotype=stats_data.get('chronotype', "Ночной сыч"),
        post_style=stats_data.get('post_style', "Базовые мысли"),
        avg_len=stats_data.get('avg_len', 50),
        approval_pct=stats_data.get('approval_pct', 85),
        badges=stats_data.get('badges', ["Анон"]),
        active_items=stats_data.get('active_items'),
        duel_wins=stats_data.get('duel_wins', 0),
        duel_losses=stats_data.get('duel_losses', 0),
        gear_defense=stats_data.get('gear_defense', 0),
        gear_toxicity=stats_data.get('gear_toxicity', 0),
        gear_charisma=stats_data.get('gear_charisma', 0),
        gear_luck=stats_data.get('gear_luck', 0)
    )

    text_report = _format_text_report(card_data)
    buf = draw_user_stats_card(card_data, theme=theme)
    return buf, text_report


def draw_user_stats_card(data, theme: str = 'auto') -> io.BytesIO:
    from PIL import Image, ImageDraw, ImageFont

    if isinstance(data, dict):
        data = UserStatsCardData(
            user_id=data.get('user_id', 0),
            board_id=data.get('board_id', 'b'),
            schizo_name=data.get('schizo_name', f"Анон [{get_anon_id(data.get('user_id', 0))}]"),
            role_name=data.get('role_name', 'Анонимус'),
            custom_prefix=data.get('custom_prefix', ''),
            role=data.get('role', 'user'),
            posts_count=data.get('posts_count', 0),
            rx_received=data.get('rx_received', data.get('reactions_received', 0)),
            rx_given=data.get('rx_given', data.get('reactions_given', 0)),
            mutes_count=data.get('mutes_count', 0),
            balance=data.get('balance', 0.0),
            cringe_factor=data.get('cringe_factor', 10),
            rank=data.get('rank', 1),
            total_users=data.get('total_users', 100),
            slang_comment=data.get('slang_comment', 'Обычный посетитель'),
            fav_board=data.get('fav_board', 'b'),
            chronotype=data.get('chronotype', 'Ночной сыч'),
            post_style=data.get('post_style', 'Базовые мысли'),
            avg_len=data.get('avg_len', 50),
            approval_pct=data.get('approval_pct', 85),
            badges=data.get('badges', ['Анон']),
            active_items=data.get('active_items'),
            duel_wins=data.get('duel_wins', 0),
            duel_losses=data.get('duel_losses', 0),
            gear_defense=data.get('gear_defense', 0),
            gear_toxicity=data.get('gear_toxicity', 0),
            gear_charisma=data.get('gear_charisma', 0),
            gear_luck=data.get('gear_luck', 0)
        )

    safe_uid = _safe_int(data.user_id)
    safe_mutes = _safe_int(data.mutes_count)
    safe_cringe = max(0, min(100, _safe_int(data.cringe_factor)))
    safe_rank = _safe_int(data.rank)
    safe_balance = _safe_float(data.balance, default=0.0)

    if theme == 'auto':
        if safe_mutes >= 3 or safe_cringe >= 80:
            theme = 'crimson'
        elif safe_rank <= 3 or safe_balance >= 500:
            theme = 'gold'
        elif safe_uid % 7 == 0:
            theme = 'matrix'
        elif safe_uid % 5 == 0:
            theme = 'anime'
        else:
            theme = 'cyber'

    t = CARD_THEMES.get(theme, CARD_THEMES['cyber'])

    W, H = 960, 540
    img = Image.new("RGBA", (W, H), t['bg'])
    draw = ImageDraw.Draw(img)

    def get_f(name: str, size: int):
        paths = [
            f"C:/Windows/Fonts/{name}.ttf",
            f"C:/Windows/Fonts/{name}",
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf"
        ]
        for p in paths:
            if os.path.exists(p):
                try: return ImageFont.truetype(p, size)
                except Exception: pass
        return ImageFont.load_default()

    f_title = get_f("segoeuib", 24)
    f_subtitle = get_f("segoeui", 14)
    f_num = get_f("segoeuib", 22)
    f_label = get_f("segoeui", 12)
    f_badge = get_f("segoeuib", 12)
    f_footer = get_f("segoeui", 11)

    def fit_text(text_val: str, font_obj, max_w: float) -> str:
        s = _clean_singleline(text_val)
        if draw.textlength(s, font=font_obj) <= max_w:
            return s
        ell = "..."
        while len(s) > 1 and draw.textlength(s + ell, font=font_obj) > max_w:
            s = s[:-1]
        return (s.rstrip() + ell) if s else ""

    # 1. Background grid dots
    for x in range(25, W - 25, 28):
        for y in range(25, H - 25, 28):
            draw.point((x, y), fill=t['grid_dot'])

    # Outer border
    draw.rounded_rectangle([14, 14, W - 14, H - 14], radius=16, outline=t['border'], width=2)

    # 2. Header Area
    av_x, av_y, av_s = 36, 32, 70
    draw.rounded_rectangle([av_x, av_y, av_x + av_s, av_y + av_s], radius=12, fill=t['header_fill'], outline=t['header_border'], width=2)

    rng = random.Random(safe_uid)
    av_color = t['accent_default']
    grid = [[rng.random() > 0.45 for _ in range(3)] for _ in range(5)]
    pw = 9
    ox, oy = av_x + 12, av_y + 12
    for r in range(5):
        for c in range(3):
            if grid[r][c]:
                draw.rectangle([ox + c * pw, oy + r * pw, ox + (c + 1) * pw - 1, oy + (r + 1) * pw - 1], fill=av_color)
                if c < 2:
                    draw.rectangle([ox + (4 - c) * pw, oy + r * pw, ox + (5 - c) * pw - 1, oy + (r + 1) * pw - 1], fill=av_color)

    # User Header Text (bounded before top-right badge box at W - 240)
    max_hdr_w = (W - 240) - 126 - 16
    draw.text((126, 34), fit_text(data.schizo_name or "Анон", f_title, max_hdr_w), font=f_title, fill=t['title_color'])

    clean_prefix = _clean_singleline(data.custom_prefix)
    prefix_str = f"Титул: [{clean_prefix}]  •  " if clean_prefix else ""
    board_tag = f"/{_clean_singleline(data.fav_board) or 'b'}/"
    role_tag = f"Статус: {(_clean_singleline(data.role) or 'anon').upper()}"
    sub_text = fit_text(f"{prefix_str}Доска: {board_tag}  •  {role_tag}", f_subtitle, max_hdr_w)
    draw.text((126, 70), sub_text, font=f_subtitle, fill=t['subtitle_color'])

    # Top Right Verification & ID
    draw.rounded_rectangle([W - 240, 32, W - 36, 76], radius=10, fill=t['header_fill'], outline=t['header_border'], width=1)
    dot_color = t['accent_primary'] if safe_cringe < 50 else t['bar_danger']
    draw.ellipse([W - 225, 50, W - 213, 62], fill=dot_color)
    draw.text((W - 204, 40), f"TGACH {t['name'].upper()}", font=f_badge, fill=t['subtitle_color'])
    draw.text((W - 204, 54), f"ID: Анон [{get_anon_id(safe_uid)}]", font=f_label, fill=t['title_color'])

    # 3. Key Metrics (6 Cards in 3x2 Grid)
    safe_posts = _safe_int(data.posts_count)
    safe_rx_recv = _safe_int(data.rx_received)
    safe_rx_given = _safe_int(data.rx_given)
    safe_total_users = _safe_int(data.total_users, 100)
    safe_approval = _safe_int(data.approval_pct, 85)
    safe_avg_len = _safe_int(data.avg_len)
    safe_bal_int = _safe_int(safe_balance)
    cards = [
        ("ПОСТЫ И РАНГ", f"{safe_posts:,}", f"Ранг #{safe_rank} из {safe_total_users}", t['accent_default']),
        ("РЕАКЦИИ", f"+{safe_rx_recv:,}", f"Одобрение: {safe_approval}%", t['accent_primary']),
        ("ПОСТАВЛЕНО", f"{safe_rx_given:,}", "Активность в тредах", t['accent_default']),
        ("АКТИВЫ", f"{safe_bal_int:,} ₪", "Шекели на балансе", t['accent_primary']),
        ("ХРОНОТИП", f"{_clean_singleline(data.chronotype) or 'Ночной сыч'}", "Пик активности анона", t['accent_default']),
        ("СТИЛЬ ПОСТИНГА", f"{_clean_singleline(data.post_style) or 'Базовые мысли'}", f"Ср. длина: {safe_avg_len} симв.", t['accent_primary']),
    ]

    grid_x, grid_y = 36, 126
    cw, ch = 280, 94
    gap_x, gap_y = 18, 14
    card_inner_w = cw - 28

    for i, (title, val, sub, accent) in enumerate(cards):
        col = i % 3
        row = i // 3
        cx = grid_x + col * (cw + gap_x)
        cy = grid_y + row * (ch + gap_y)

        draw.rounded_rectangle([cx, cy, cx + cw, cy + ch], radius=10, fill=t['card_bg'], outline=t['card_border'], width=1)
        draw.rectangle([cx + 14, cy, cx + 55, cy + 2], fill=accent)
        draw.text((cx + 14, cy + 10), title, font=f_label, fill=t['subtitle_color'])

        val_str = str(val)
        val_font = f_num
        val_y = cy + 30
        if draw.textlength(val_str, font=val_font) > card_inner_w:
            for sz in (19, 17, 15, 13):
                cand_f = get_f("segoeuib", sz)
                if draw.textlength(val_str, font=cand_f) <= card_inner_w:
                    val_font = cand_f
                    val_y = cy + 30 + max(0, (22 - sz) // 2)
                    break
            else:
                val_font = get_f("segoeuib", 13)
                val_y = cy + 34
                val_str = fit_text(val_str, val_font, card_inner_w)

        draw.text((cx + 14, val_y), val_str, font=val_font, fill=t['title_color'])
        draw.text((cx + 14, cy + 66), fit_text(sub, f_label, card_inner_w), font=f_label, fill=t['subtitle_color'])

    # 4. Badges / Achievements Row
    by = 352
    g_def = _safe_int(data.gear_defense)
    g_tox = _safe_int(data.gear_toxicity)
    g_cha = _safe_int(data.gear_charisma)
    g_luck = _safe_int(data.gear_luck)
    if (g_def or g_tox or g_cha or g_luck) == 0 and data.active_items:
        try:
            from wardrobe_engine import get_wardrobe_total_stats
            w_st = get_wardrobe_total_stats(data.active_items)
            g_def = _safe_int(w_st.get("total_defense"))
            g_tox = _safe_int(w_st.get("total_toxicity"))
            g_cha = int(round((_safe_float(w_st.get("tips_mult"), 1.0) - 1.0) * 100)) + (10 if w_st.get("active_set_name") else 0)
            g_luck = _safe_int(w_st.get("casino_bonus_pct")) + int(round(_safe_float(w_st.get("lootbox_flat_chance"), 0.0) * 100))
            data.gear_defense = g_def
            data.gear_toxicity = g_tox
            data.gear_charisma = g_cha
            data.gear_luck = g_luck
        except Exception:
            pass
    gear_info = (
        f" [🛡️ {_signed_int_str(g_def)}  ☣️ {_signed_int_str(g_tox)}  "
        f"🎭 {_signed_int_str(g_cha, '%')}  🍀 {_signed_int_str(g_luck, '%')}]"
    )
    active_set_label = ""
    gear_status_flags = []
    if data.active_items:
        try:
            from wardrobe_engine import get_equipped_gear, get_expired_equipped_gear, get_active_set_bonuses
            eq_png = get_equipped_gear(data.active_items)
            exp_png = get_expired_equipped_gear(data.active_items)
            sets_png = get_active_set_bonuses(data.active_items)
            if sets_png:
                active_set_label = _clean_singleline(sets_png[0].get("name", ""))
                if len(active_set_label) > 34:
                    active_set_label = active_set_label[:33].rstrip() + "…"
            if any(it and (it.get("is_broken") or it.get("broken")) for it in eq_png.values()):
                gear_status_flags.append("СЛОМАНО")
            if exp_png:
                if any(not it.get("missing_ttl") for it in exp_png.values()):
                    gear_status_flags.append("ПРОСРОЧЕНО")
                if any(it.get("missing_ttl") for it in exp_png.values()):
                    gear_status_flags.append("НЕТ TTL")
        except Exception:
            pass
    set_tag = f" • {active_set_label}" if active_set_label else ""
    status_tag = f" [{' / '.join(gear_status_flags)}]" if gear_status_flags else ""
    row4_hdr = fit_text(f"ДОСТИЖЕНИЯ И ЭКИПИРОВКА{gear_info}{set_tag}{status_tag}:", f_badge, W - 72)
    draw.text((36, by), row4_hdr, font=f_badge, fill=t['subtitle_color'])
    bx = 36
    max_bx = W - 36

    badge_colors = {
        "Легенда": (255, 200, 40, 255),
        "Базовик": (0, 230, 150, 255),
        "Рецидивист": (255, 80, 80, 255),
        "В фольге": (0, 200, 255, 255),
        "Под щитом": (180, 120, 255, 255),
        "Олигарх": (255, 215, 0, 255),
        "Сыч-ветеран": (255, 140, 40, 255),
        "Активист": (0, 180, 255, 255),
        "Ньюфаг": (120, 200, 120, 255),
        "Чист перед законом": (100, 220, 200, 255),
        "Нищук": (150, 160, 170, 255),
        "С говном": (180, 120, 60, 255),
        "Дуэлянт": (255, 60, 60, 255),
        "Гладиатор": (220, 100, 60, 255),
        "СЛОМАНО": (255, 65, 85, 255),
        "ПРОСРОЧЕНО": (255, 175, 45, 255),
        "НЕТ TTL": (220, 195, 70, 255),
    }

    raw_badges = data.badges if isinstance(data.badges, (list, tuple, set)) else []
    badge_list = [str(b) for b in raw_badges if b] or ["Анон"]
    for flag in gear_status_flags:
        if flag not in badge_list:
            badge_list.append(flag)

    for raw_badge in badge_list:
        b_name = _clean_singleline(raw_badge)
        for em in ["👑", "🔥", "⚡", "💎", "🚨", "🕊️", "💰", "📉", "👽", "🛡️", "🐒", "🌱"]:
            b_name = b_name.replace(em, "").strip()
        if not b_name:
            continue

        b_color = badge_colors.get(b_name, t['accent_default'])
        avail_w = max_bx - bx
        if avail_w < 54:
            break
        bw = int(draw.textlength(b_name, font=f_badge)) + 34
        if bx + bw > max_bx:
            if bx == 36:
                b_name = fit_text(b_name, f_badge, avail_w - 36)
                bw = int(draw.textlength(b_name, font=f_badge)) + 34
                if not b_name or bx + bw > max_bx:
                    break
            else:
                break

        outline_col = b_color if b_name in ("СЛОМАНО", "ПРОСРОЧЕНО", "НЕТ TTL") else t['card_border']
        draw.rounded_rectangle([bx, by + 18, bx + bw, by + 46], radius=8, fill=t['card_bg'], outline=outline_col, width=1)
        draw.ellipse([bx + 10, by + 28, bx + 18, by + 36], fill=b_color)
        draw.text((bx + 24, by + 24), b_name, font=f_badge, fill=t['title_color'])
        bx += bw + 12

    # 5. Degradation Progress Bar
    bar_y = 428
    draw.text((36, bar_y), "ШКАЛА ДЕГРАДАЦИИ", font=f_badge, fill=t['subtitle_color'])
    pct_str = f"{safe_cringe}%"
    pct_w = int(draw.textlength(pct_str, font=f_badge))
    draw.text((W - 36 - pct_w, bar_y), pct_str, font=f_badge, fill=t['bar_danger'] if safe_cringe > 50 else t['bar_color'])

    track_w = W - 72
    draw.rounded_rectangle([36, bar_y + 18, 36 + track_w, bar_y + 30], radius=6, fill=t['header_fill'])

    fill_w = min(track_w, max(12, int(track_w * (safe_cringe / 100.0))))
    bar_color = t['bar_danger'] if safe_cringe > 60 else t['bar_color']
    draw.rounded_rectangle([36, bar_y + 18, 36 + fill_w, bar_y + 30], radius=6, fill=bar_color)

    # 6. Footer
    draw.line([36, H - 42, W - 36, H - 42], fill=t['card_border'], width=1)
    draw.text((36, H - 30), "ТГАЧ • АНОНИМНАЯ ИМИДЖБОРДА", font=f_footer, fill=t['footer_text'])
    draw.text((W - 180, H - 30), "t.me/dvach_chatbot", font=f_footer, fill=t['footer_brand'])

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format='png')
    buf.seek(0)
    return buf

if __name__ == "__main__":
    imgs = generate_all_charts()
    print(f"Generated {len(imgs)} weekly charts successfully.")
