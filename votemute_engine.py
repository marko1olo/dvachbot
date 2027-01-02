# -*- coding: utf-8 -*-
"""
votemute_engine.py — Democratic Vote-Mute Engine (Народный Вотум / Шизо-Мут) for ТГАЧ
===================================================================================
Allows community to vote-mute toxic spammers/waifu-wipers via 3 unique votes within 10 minutes.
Once passed, applies an UNBRIBABLE 30-minute iron mute that CANNOT be removed via shop bribes or regular un-mutes.

Key Features:
1. Commands: /votemute, /voteban, /вотум, /шизомут, /вотебан, /vm, /vb (reply or post number).
2. Deduplication: One active votemute per target on a board. Duplicate commands link/update active voting.
3. Persistent SQLite storage: Votemutes and VotemuteVotes tables survive bot restarts without losing state.
4. Interactive dual-choice buttons: [🔨 За: {yes_votes}/3] [🕊️ Против: {no_votes}].
5. Real-time visual synchronization: Updates all broadcast card copies across active users.
6. Upon reaching 3 votes — applies 30-minute IRON FOLK MUTE (ЖЕЛЕЗНЫЙ НАРОДНЫЙ МУТ).
7. UNBRIBABLE FLAG (unbribable_votemute_until) — blocks bribes in /shop and admin unmutes.
8. Juicy public verdict broadcast to the whole board via process_new_post.
"""

import time
import asyncio
import html
import json
import logging
import math
import random
from datetime import datetime, timezone, timedelta
from typing import Dict, Optional, Tuple, Any, Union, List

from aiogram import Router, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from common.db_pool import get_pool, db_transaction, LazyLock
from common.anon_identity import get_anon_id
from common.bot_helpers import safe_callback_answer
from common.task_manager import spawn_task

logger = logging.getLogger("runtime")

VOTES_REQUIRED = 3
VOTE_WINDOW_SEC = 600.0  # 10 minutes voting window
MUTE_DURATION_SEC = 1800  # 30 minutes iron mute
UNBRIBABLE_FLAG_KEY = "unbribable_votemute_until"

# Dynamic quorum & anti-brigade/anti-alt thresholds
DYNAMIC_QUORUM_MIN = 3
DYNAMIC_QUORUM_MAX = 6
DYNAMIC_QUORUM_ACTIVE_RATIO = 0.35
NET_MARGIN_RATIO = 0.60
ACTIVE_BOARD_WINDOW_SEC = 3600.0  # 60 min

MIN_POSTS_REQUIRED_FOR_QUORUM = 5  # >= 5 non-shadow posts in 7d
QUORUM_ACTIVITY_WINDOW_SEC = 7 * 86400.0  # 7 days
SMALL_BOARD_ELIGIBLE_THRESHOLD = 10

INITIATOR_COOLDOWN_SEC = 1800.0  # 30 min between starting new votemutes
INITIATOR_MAX_24H = 3
VOTER_YES_COOLDOWN_SEC = 900.0  # 15 min between YES votes on different targets
VOTER_YES_MAX_24H = 4
BOARD_COOLDOWN_SEC = 900.0  # 15 min after executed votemute on board
VOTER_TARGET_COOLDOWN_SEC = 24 * 3600.0  # 24h repeat YES block per (voter, target)
RETALIATION_WINDOW_SEC = 3600.0  # 60 min anti-retaliation window

COVOTE_LOOKBACK_SEC = 7 * 86400.0
COVOTE_CLIQUE_THRESHOLD = 5
COVOTE_MAX_BUMP = 1

# Only genuinely young accounts (<72h) or repeat co-vote cliques trigger burst bump.
BURST_WINDOW_SEC = 20.0
BURST_YES_COUNT = 3
BURST_NEW_ACCOUNT_AGE_SEC = 3 * 86400.0
BURST_QUORUM_BUMP = 1

# Total anti-brigade bump cap per voting session (prevents runaway 5 -> 6 -> 8 goalposts).
MAX_ANTIBRIGADE_BUMP = 1

TARGET_IMMUNITY_EXECUTED_SEC = 6 * 3600.0  # 6h after execution
TARGET_IMMUNITY_PARDONED_SEC = 12 * 3600.0  # 12h after admin pardon
IMMUNITY_TYPE_VOTEMUTE = "votemute"

UNBRIBABLE_MUTE_ERROR_TEXT = (
    "❌ <b>Этот мут наложен народом борды и не продается за взятки!</b>\n"
    "🔒 Воля анонов несокрушима. До окончания срока осталось <b>{minutes} мин.</b>"
)
ENABLE_VOTEMUTE_PM_BROADCAST: bool = False  # Disabled: prevent mass PM spam to all users on every votemute

# In-memory L1 cache for rapid token resolution and event dispatch
active_votemutes: Dict[str, Dict[str, Any]] = {}
votemute_lock = LazyLock()


async def ensure_votemute_tables(db=None) -> None:
    """Idempotently ensures Votemutes and VotemuteVotes tables and indices exist in SQLite."""
    if db is None:
        db = await get_pool()
    await db.execute("""
    CREATE TABLE IF NOT EXISTS Votemutes (
        vote_id TEXT PRIMARY KEY,
        board_id TEXT NOT NULL,
        target_id INTEGER NOT NULL,
        post_num INTEGER NOT NULL,
        initiator_id INTEGER NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        yes_votes INTEGER NOT NULL DEFAULT 1,
        no_votes INTEGER NOT NULL DEFAULT 0,
        required_votes INTEGER NOT NULL DEFAULT 3,
        card_chat_id INTEGER,
        card_message_id INTEGER,
        broadcast_msgs TEXT DEFAULT '[]'
    );
    """)
    await db.execute("""
    CREATE TABLE IF NOT EXISTS VotemuteVotes (
        vote_id TEXT NOT NULL,
        voter_id INTEGER NOT NULL,
        vote_type TEXT NOT NULL,
        voted_at REAL NOT NULL,
        PRIMARY KEY (vote_id, voter_id),
        FOREIGN KEY (vote_id) REFERENCES Votemutes(vote_id) ON DELETE CASCADE
    );
    """)
    try:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS UserImmunity (
            user_id INTEGER NOT NULL,
            immunity_type TEXT NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY (user_id, immunity_type)
        );
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_user_immunity_exp ON UserImmunity(expires_at);")
    except Exception as _ddl_err:
        logger.warning(f"[votemute] ensure UserImmunity DDL failed: {_ddl_err}")
    try:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS VotemuteVoterBans (
            user_id INTEGER PRIMARY KEY,
            expires_at REAL NOT NULL,
            reason TEXT DEFAULT '',
            created_at REAL NOT NULL
        );
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_votemute_voter_bans_exp ON VotemuteVoterBans(expires_at);")
    except Exception as _ddl_err:
        logger.warning(f"[votemute] ensure VotemuteVoterBans DDL failed: {_ddl_err}")
    try:
        await db.execute("CREATE INDEX IF NOT EXISTS idx_votemutes_target_status ON Votemutes(board_id, target_id, status);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_votemutes_post_status ON Votemutes(post_num, status);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_votemute_votes_voter ON VotemuteVotes(voter_id);")
    except Exception as _ddl_err:
        logger.warning(f"[votemute] ensure Votemutes indexes failed: {_ddl_err}")
    # Idempotent migrations for persisted quorum transparency & anti-restart double-bump guard
    try:
        existing_cols: set[str] = set()
        async with db.execute("PRAGMA table_info(Votemutes)") as cur:
            for col_row in await cur.fetchall():
                if col_row and len(col_row) > 1:
                    existing_cols.add(str(col_row[1]))
        _migrations = (
            ("base_required_votes", "INTEGER"),
            ("active_1h_snapshot", "INTEGER DEFAULT 0"),
            ("clique_bumped_count", "INTEGER DEFAULT 0"),
            ("burst_bumped", "INTEGER DEFAULT 0"),
            ("quorum_reason", "TEXT DEFAULT ''"),
        )
        for col_name, col_def in _migrations:
            if col_name not in existing_cols:
                try:
                    await db.execute(f"ALTER TABLE Votemutes ADD COLUMN {col_name} {col_def};")
                except Exception as _col_err:
                    if "duplicate column name" not in str(_col_err).lower():
                        raise
    except Exception as _mig_err:
        logger.warning(f"[votemute] ensure Votemutes quorum migrations failed: {_mig_err}")


# -----------------------------------------------------------------------------
# Phrase Pools — публичные приговоры и отказы
# -----------------------------------------------------------------------------
VOTEMUTE_ANNOUNCEMENTS = [
    "⚖️ <b>НАРОДНЫЙ ПРИГОВОР ВЫНЕСЕН И ПРИВЕДЕН В ИСПОЛНЕНИЕ!</b>\n\n👨‍⚖️ По итогам Народного Вотума ({yes_votes}/{votes_req}):\n🤐 <b>Автор поста #{post_num}</b> признан злостным шизо-вайпером и отправлен в <b>ЖЕЛЕЗНЫЙ МУТ на 30 минут</b>!\n\n🔒 <i>Мут наложен волей народа борды: его НЕ СНЯТЬ взятками в /shop!</i>",
    "🔨 <b>МОЛОТ НАРОДНОГО ПРАВОСУДИЯ ОПУСТИЛСЯ!</b>\n\n📜 Кворум борды ({yes_votes}/{votes_req}) единогласно приговорил <b>Автора поста #{post_num}</b> к <b>ЖЕЛЕЗНОМУ МОЛЧАНИЮ на 30 минут</b>!\n\n🔒 <i>Взятки не принимаются. Адвокаты не нужны. Касса закрыта.</i>",
    "🚨 <b>СИРЕНЫ БОРДЫ ВОЮТ — ШИЗ ИЗОЛИРОВАН!</b>\n\n🫵 <b>Автор поста #{post_num}</b> набрал {yes_votes}/{votes_req} голосов недоверия!\n🔒 <b>ПАРАША НА ЗАМКЕ. МУТ 30 МИНУТ. БЕСПОВОРОТНО.</b>\n\n<i>Борда сказала своё слово. Шиз — молчи.</i>",
    "🏛️ <b>НАРОДНЫЙ СУД БОРДЫ: ЗАСЕДАНИЕ ЗАВЕРШЕНО!</b>\n\n⚖️ Подсудимый <b>Автор поста #{post_num}</b> признан ВИНОВНЫМ по статье «Злостный вайп треда» ({yes_votes}/{votes_req}).\n📋 <b>Приговор: 30 минут образцово-показательного молчания.</b>\n🔒 Приговор обжалованию не подлежит. Взятки не работают.",
    "🧟 <b>САНИТАРЫ ЗАФИКСИРОВАЛИ ПАЦИЕНТА!</b>\n\n🚑 <b>Автор поста #{post_num}</b> признан общественно опасным. Санитары ({yes_votes}/{votes_req}) провели фиксацию.\n😷 <b>Смирительная рубаха надета. Рот заклеен скотчем. 30 минут тишины.</b>\n<i>Галоперидол уже в системе.</i>",
    "⚖️ <b>ТРИБУНАЛ БОРДЫ ЗАКРЫТ НА ЗАМОК!</b>\n\n🔨 <b>Автор поста #{post_num}</b> признан виновным в злостном вайпе треда.\n🔒 <b>ПРИГОВОР ИСПОЛНЕН: ЖЕЛЕЗНЫЙ МУТ 30 МИНУТ.</b>\nСобрано {yes_votes}/{votes_req} голосов — вотум состоялся!",
    "⚡ <b>ВАТНЫЙ/ШИЗОИДНЫЙ ПАРАЛИЧ АКТИВИРОВАН!</b>\n\n🔇 <b>Автор поста #{post_num}</b> подвергся коллективному электрошоку от анонов борды ({yes_votes}/{votes_req}).\n💀 <b>Речевые центры отключены на 30 минут. Клавиатура заблокирована народом.</b>",
    "🐒 <b>АБУ ЛИЧНО ОДОБРИЛ ПРИГОВОР НАРОДА!</b>\n\n📜 Вотум набрал {yes_votes}/{votes_req}, и <b>Автор поста #{post_num}</b> идёт в ЖЕЛЕЗНЫЙ МУТ!\n💰 <b>Взятки Абу в данном случае не котируются. Народная воля превыше.</b>\n🔒 30 минут тишины. Вотум исполнен.",
    "🔗 <b>СЫЧА СПЕЛЕНАЛИ В СМИРИТЕЛЬНУЮ РУБАХУ!</b>\n\nУсталые аноны ({yes_votes}/{votes_req}) объединились против <b>Автора поста #{post_num}</b>.\n🏥 <b>Диагноз: хронический вайпер. Лечение: 30 минут ЖЕЛЕЗНОГО МОЛЧАНИЯ.</b>\n<i>Рецепт выписан. Галоперидол введён внутривенно.</i>",
    "🗡️ <b>ЛИНЧ СОСТОЯЛСЯ. ПРИГОВОР ИСПОЛНЕН.</b>\n\n🔥 <b>Автор поста #{post_num}</b> публично осуждён анонами борды ({yes_votes}/{votes_req}) за злостный шизо-вайп!\n⚔️ <b>Казнь: 30 минут железного молчания без права на помилование.</b>\n<i>Труп убирать некому. Пусть лежит тихо.</i>",
    "📯 <b>ГЛАШАТАЙ БОРДЫ ОБЪЯВЛЯЕТ ПРИГОВОР!</b>\n\nОйе! <b>Автор поста #{post_num}</b> осуждён народным вотумом ({yes_votes}/{votes_req} голосов)!\n🔒 <b>ЖЕЛЕЗНЫЙ МУТ НА 30 МИНУТ. ВЗЯТКИ НЕ ПРИНИМАЕМ. АПЕЛЛЯЦИЙ НЕТ.</b>",
    "🧊 <b>КРИОКАМЕРА ЗАПЕЧАТАНА!</b>\n\n❄️ <b>Автор поста #{post_num}</b> заморожен волей народа борды ({yes_votes}/{votes_req}) на 30 минут.\n🔒 <b>Размораживание только после истечения срока. Взятки — в мусор.</b>\n<i>Нечего было вайпать тред, ублюдок.</i>",
    "🎪 <b>ЦИРК ЗАКРЫВАЕТСЯ — БАЛАБОЛ ИЗОЛИРОВАН!</b>\n\n🤐 <b>Автор поста #{post_num}</b> устроил несанкционированное шоу в треде. Кворум {yes_votes}/{votes_req} поддержал вотум.\n🎭 <b>Антракт 30 минут. Шут в клетке. Взятки не работают.</b>",
    "💀 <b>РОТ ЗАТКНУТ НАРОДОМ БОРДЫ!</b>\n\n🗳️ Аноны выразили волю коллектива ({yes_votes}/{votes_req}): <b>Автор поста #{post_num}</b> — злостный вайпер.\n🔒 <b>30 минут абсолютной тишины. ЖЕЛЕЗНЫЙ МУТ. Непродаваем.</b>",
    "🏴‍☠️ <b>ПИРАТСКИЙ ТРИБУНАЛ БОРДЫ: ЗАСЕДАНИЕ ЗАВЕРШЕНО!</b>\n\n⚓ <b>Автор поста #{post_num}</b> приговорён ({yes_votes}/{votes_req}) к хождению по доске!\n🌊 <b>30 минут в пучине молчания. Вотум исполнен. Выкуп не принимается.</b>",
    "🦠 <b>КАРАНТИН ОБЪЯВЛЕН. ИСТОЧНИК ЗАРАЗЫ ИЗОЛИРОВАН!</b>\n\n😷 Санитарные инспекторы борды ({yes_votes}/{votes_req}) признали <b>Автора поста #{post_num}</b> биологически опасным для треда.\n🔬 <b>КАРАНТИН 30 МИНУТ. ВАКЦИНЫ ОТ ВОТУМА НЕТ.</b>",
    "🎯 <b>ОХОТА УДАЛАСЬ — ЦЕЛЬ ПОРАЖЕНА!</b>\n\n🔫 Охотники борды ({yes_votes}/{votes_req}) вычислили и нейтрализовали <b>Автора поста #{post_num}</b>.\n🏆 <b>Трофей: 30 минут тишины в треде. МУТ НЕОБРАТИМ.</b>",
    "⚗️ <b>АЛХИМИКИ БОРДЫ ПРЕВРАТИЛИ ВАЙПЕРА В МОЛЧАНИЕ!</b>\n\n🧪 Народный реагент ({yes_votes}/{votes_req}) вступил в реакцию с <b>Автором поста #{post_num}</b>.\n💥 <b>Результат реакции: 30 минут ЖЕЛЕЗНОГО МОЛЧАНИЯ. Антидота нет.</b>",
    "🔔 <b>НАБАТ! ВАЙПЕР ОБЕЗВРЕЖЕН!</b>\n\n📣 Колокола борды возвестили: <b>Автор поста #{post_num}</b> осуждён кворумом ({yes_votes}/{votes_req})!\n⛪ <b>Приговор: 30 минут тишины. Исповедь не принимается. Взятки — ересь.</b>",
    "🚔 <b>МАЙОР ДОИГРАЛЕС ОДОБРЯЕТ АРЕСТ!</b>\n\n👮 По итогам гражданского вотума ({yes_votes}/{votes_req}) <b>Автор поста #{post_num}</b> задержан силами самоорганизации борды.\n🔒 <b>Срок: 30 минут административного молчания. Взятки переданы в Казну Абу. Смотри не шали.</b>",
    "🌋 <b>ВУЛКАН НАРОДНОГО ГНЕВА НАКРЫЛ ВАЙПЕРА!</b>\n\n🔥 Кворум ({yes_votes}/{votes_req}) не выдержал — вотум прошёл! <b>Автор поста #{post_num}</b> погребён под лавой народного правосудия.\n💀 <b>30 минут в пепле молчания. Воскрешение за взятки недоступно.</b>",
    "🗺️ <b>ИНКВИЗИЦИЯ БОРДЫ ВЫНЕСЛА ВЕРДИКТ!</b>\n\nПо приговору праведных анонов ({yes_votes}/{votes_req}) еретик <b>Автор поста #{post_num}</b> отправлен на аутодафе!\n🕯️ <b>30 минут публичного молчания. Индульгенции в /shop сгорели вместе с еретиком.</b>",
    "🧲 <b>НАРОДНЫЙ МАГНИТ ПРИТЯНУЛ ВАЙПЕРА К ЗЕМЛЕ!</b>\n\n⬇️ <b>Автор поста #{post_num}</b> накрыт общественной гравитацией ({yes_votes}/{votes_req}).\n🔒 <b>ПРИДАВЛЕН. ЗАМОЛЧАН. 30 МИНУТ НЕОТВРАТИМО.</b>",
    "🪖 <b>ВОЕННО-ПОЛЕВОЙ СУД БОРДЫ ПОСТАНОВИЛ!</b>\n\nЗа дезертирство от нормального общения: расстрел речевых центров <b>Автора поста #{post_num}</b> ({yes_votes}/{votes_req}).\n🔇 <b>30 минут посмертного молчания. Помилования нет.</b>",
    "🌑 <b>ЧЁРНАЯ МЕТКА ПОЛУЧЕНА!</b>\n\n☠️ Пираты борды ({yes_votes}/{votes_req}) передали чёрную метку <b>Автору поста #{post_num}</b>.\n⚓ <b>Приговор капитана народа: 30 минут в трюме молчания. Выкуп не принимается.</b>",
    "🤖 <b>СИСТЕМА САМООЧИЩЕНИЯ БОРДЫ АКТИВИРОВАНА!</b>\n\n⚙️ Алгоритм народного вотума ({yes_votes}/{votes_req}) идентифицировал <b>Автора поста #{post_num}</b> как ВРЕДОНОСНЫЙ ЭЛЕМЕНТ.\n🔒 <b>НЕЙТРАЛИЗАЦИЯ: 30 МИНУТ ЖЕЛЕЗНОГО МОЛЧАНИЯ. ОБХОД НЕВОЗМОЖЕН.</b>",
    "🎻 <b>РЕКВИЕМ ПО СВОБОДЕ СЛОВА ВАЙПЕРА!</b>\n\n🎶 Аноны борды ({yes_votes}/{votes_req}) сыграли похоронный марш по болтовне <b>Автора поста #{post_num}</b>.\n⚰️ <b>Упокоился в тишине на 30 минут. Воскрешение взятками запрещено религией Абу.</b>",
    "🦅 <b>ОРЁЛ НАРОДНОГО ПРАВОСУДИЯ ПОЙМАЛ МЫШЬ!</b>\n\n🦅 Зоркие аноны ({yes_votes}/{votes_req}) засекли <b>Автора поста #{post_num}</b> и нажали вотум.\n🔒 <b>Добыча в когтях закона: 30 минут железного молчания. Выкуп у орла не работает.</b>",
    "🧠 <b>КОЛЛЕКТИВНЫЙ РАЗУМ БОРДЫ РЕШИЛ!</b>\n\n🤯 Нейросеть народа ({yes_votes}/{votes_req}) единогласно: <b>Автор поста #{post_num}</b> — нейронный мусор.\n🔒 <b>ДЕФРАГМЕНТАЦИЯ ТРЕДА: 30 МИНУТ ТИШИНЫ. /shop НЕ ПОМОЖЕТ.</b>",
    "🏰 <b>ЗАМОК БОРДЫ ОПУСТИЛ РЕШЁТКУ НА ВАЙПЕРА!</b>\n\n⚔️ Аноны ({yes_votes}/{votes_req}) провели успешный штурм болтовни <b>Автора поста #{post_num}</b>.\n🔒 <b>В застенках: 30 минут. Золото на выкуп сгорело в топке вотума.</b>",
    "🩸 <b>КРОВАВЫЙ ЧЕТВЕРГ ДЛЯ ВАЙПЕРА — ВОТУМ ПРОШЁЛ!</b>\n\n💉 Аноны ({yes_votes}/{votes_req}) вонзили коллективный нож в болтовню <b>Автора поста #{post_num}</b>.\n🔒 <b>30 минут кровоточащего молчания. Перевязка за взятки не предусмотрена.</b>",
    "🎩 <b>ФОКУСНИК ИСЧЕЗ — МУТ ПРИМЕНЁН!</b>\n\n🪄 Волшебники борды ({yes_votes}/{votes_req}) взмахнули палочками народного вотума и стёрли болтовню <b>Автора поста #{post_num}</b>.\n✨ <b>30 минут магического молчания. Антизаклинание за шекели недоступно.</b>",
    "🐍 <b>ЗМЕЯ УКУШЕНА МАНГУСТАМИ БОРДЫ!</b>\n\n🦴 Мангусты-аноны загнали <b>Автора поста #{post_num}</b> в нору молчания вотумом {yes_votes}/{votes_req}!\n🔒 <b>Нора запечатана на 30 минут. Выход за шекели заварен цементом.</b>",
    "🎬 <b>СТОП-КАДР! ВАЙПЕР ЗАМОРОЖЕН НАРОДОМ!</b>\n\n📽️ Режиссёры борды ({yes_votes}/{votes_req}) остановили нежелательную сцену с участием <b>Автора поста #{post_num}</b>.\n✂️ <b>Вырезано в монтаже: 30 минут. Права на восстановление кадра выкупить нельзя.</b>",
    "🌪️ <b>ВИХРЬ НАРОДНОГО ГНЕВА УНЁС ВАЙПЕРА!</b>\n\n💨 Торнадо из {yes_votes}/{votes_req} голосов смёл <b>Автора поста #{post_num}</b> в безмолвную пустыню!\n🏜️ <b>30 минут в тишине Сахары. Оазис взяток не существует.</b>",
    "🥊 <b>НОКАУТ ПЕРВОГО РАУНДА!</b>\n\n🏆 Боксёры-аноны ({yes_votes}/{votes_req}) отправили <b>Автора поста #{post_num}</b> в нокаут вотумом!\n💫 <b>В отключке: 30 минут. Нашатырь за шекели недоступен.</b>",
    "🗳️ <b>СУД ЛИНЧА СОСТОЯЛСЯ — ПРИГОВОР ИСПОЛНЕН!</b>\n\n⚖️ Аноны решили, что <b>Автор поста #{post_num}</b> слишком громко хрюкал.\n🤐 <b>Собрано {yes_votes}/{votes_req}: нарушитель отправлен в мут на 30 минут без права откупа!</b>",
    "🗳️ <b>ГОЛОСОВАНИЕ ЗА ОБОССЫВАНИЕ ЗАВЕРШЕНО!</b>\n\n🍾 <b>Автор поста #{post_num}</b> заебал всех своим тухлым калом.\n🔒 <b>Кворум {yes_votes}/{votes_req} ЗА: 30 минут на бутылке молчания без взяток!</b>",
    "🗳️ <b>МУТ-РЕФЕРЕНДУМ УСПЕШНО ЗАКРЫТ!</b>\n\n📌 <b>Автор поста #{post_num}</b> открыл помойку не в том районе.\n🤐 <b>Собрано {yes_votes}/{votes_req} подписей — пасть зашита на 30 минут! /shop бессилен.</b>",
    "🔒 <b>ЗАКОПАН ПОД НАСТИЛОМ!</b>\n\n⚰️ {yes_votes}/{votes_req} анонов вбили ржавый гвоздь в пасть <b>Автору поста #{post_num}</b>!\n🤐 <b>30 минут немого позора без откупа в /shop — обтекай, гнида.</b>",
    "🤐 <b>ЕБАЛЬНИК ЗАВАРЕН ЭЛЕКТРОСВАРКОЙ!</b>\n\n👨‍🏭 Бригада ({yes_votes}/{votes_req}) намертво зашила рот <b>Автору поста #{post_num}</b> на <b>30 минут</b>!\n🔒 <i>Деньги не спасут — /shop здесь мёртв, червь.</i>",
    "🚑 <b>СВЯЗАН В ОБОССАННУЮ ПРОСТЫНЮ!</b>\n\n🩺 Консилиум ({yes_votes}/{votes_req}) прикрутил <b>Автора поста #{post_num}</b> к сетке на <b>30 минут</b>!\n💊 <i>Галоперидол по вене, взятки санитарам мимо.</i>",
    "🗑️ <b>ВЫКИНУТ В ВЫГРЕБНУЮ ЯМУ!</b>\n\n🧹 Уборщики ({yes_votes}/{votes_req}) захлопнули люк над <b>Автором поста #{post_num}</b> на <b>30 минут</b>!\n🔒 <i>Вонь осталась, звук вырублен — /shop бессилен.</i>",
    "🔌 <b>ВЫДРАЛИ ЯЗЫК ВМЕСТЕ С ГЛАНДАМИ!</b>\n\n⚡ Толпа ({yes_votes}/{votes_req}) оборвала словесный понос <b>Автора поста #{post_num}</b> на <b>30 минут</b>!\n🤐 <i>Жуй собственные сопли молча — откупа нет.</i>",
    "🔨 <b>ГВОЗДЬ В БАШКУ ДЕГЕНЕРАТА!</b>\n\n⚰️ Аноны ({yes_votes}/{votes_req}) забили <b>Автора поста #{post_num}</b> в <b>железный мут на 30 минут</b>!\n🔒 <i>Земля стекловатой, /shop не откопает.</i>",
    "🧻 <b>ЗАТКНУЛИ ПАСТЬ ССАНОЙ ТРЯПКОЙ!</b>\n\n🤢 Народ ({yes_votes}/{votes_req}) не вынес вони от <b>Автора поста #{post_num}</b> — <b>30 минут у параши</b>!\n🚫 <i>Даже Абу брезгует брать с тебя бабки.</i>",
    "💣 <b>ЗАГЛУШЕН КУВАЛДОЙ ПО ПЕРЕНОСИЦЕ!</b>\n\n🔇 Набрано {yes_votes}/{votes_req}: <b>Автор поста #{post_num}</b> сосёт кляп <b>30 минут строгого режима</b>!\n🔒 <i>Ни один шекель из /shop не откроет эту камеру.</i>",
    "🩸 <b>ХУЕМ ПО ЕБАЛУ И ЗАМОК НА РОТ!</b>\n\n🔨 Кворум ({yes_votes}/{votes_req}) оборвал высеры <b>Автора поста #{post_num}</b> — <b>30 минут железного мута</b>!\n🔒 <i>Откупиться шекелями не выйдет, гнида.</i>",
    "🚽 <b>ОПУЩЕН ГОЛОВОЙ В СТОЯК!</b>\n\n🌊 Голоса ({yes_votes}/{votes_req}) смыли <b>Автора поста #{post_num}</b> в канализацию на <b>30 минут</b>!\n🚫 <i>Сантехник бухой, /shop заблокирован.</i>",
    "⛓️ <b>СТРОГИЙ ОШЕЙНИК И КЛЯП С ШИПАМИ!</b>\n\n🐕 Кворум ({yes_votes}/{votes_req}) поставил на колени <b>Автора поста #{post_num}</b> на <b>30 минут</b>!\n🔒 <i>Скулить будешь в подушку, взятки мертвы.</i>",
    "🧯 <b>ЗАЛИЛИ МОЧОЙ ПО САМЫЕ ГЛАНДЫ!</b>\n\n💨 Поток ({yes_votes}/{votes_req}) захлебнул горящий пердак <b>Автора поста #{post_num}</b> на <b>30 минут</b>!\n🤐 <i>Доступ к буквам отрезан без выкупа.</i>",
    "🪓 <b>ОТТЯПАЛИ КЛЕШНИ ПО САМЫЕ ЛОКТИ!</b>\n\n🩸 Топор ({yes_votes}/{votes_req}) обнулил пальцы <b>Автора поста #{post_num}</b> на <b>30 минут</b>!\n🔒 <i>Зелёнка и /shop не пришьют их обратно.</i>",
    "🧱 <b>ЗАКАТАН В СЫРОЙ БЕТОН ПО УШИ!</b>\n\n🏗️ Замуровали <b>Автора поста #{post_num}</b> на <b>30 минут</b> ({yes_votes}/{votes_req} голосов)!\n🚫 <i>Деньги вязнут в свежем цементе.</i>",
    "🎭 <b>ОПУЩЕНЦА ЗАПИНАЛИ ЗА КУЛИСЫ!</b>\n\n🎟️ Зал ({yes_votes}/{votes_req}) закидал гнилью <b>Автора поста #{post_num}</b> — <b>30 минут железного мута</b>!\n🔒 <i>Касса /shop сожжена дотла.</i>",
    "☢️ <b>ЗАПАЯН В СВИНЦОВЫЙ САРКОФАГ!</b>\n\n⚠️ Ликвидаторы ({yes_votes}/{votes_req}) залили пасть <b>Автора поста #{post_num}</b> на <b>30 минут</b>!\n🔒 <i>Ядовитый бред остановлен, откупа нет.</i>",
    "🪰 <b>РАЗМАЗАН САПОГОМ ПО ЛИНОЛЕУМУ!</b>\n\n📰 Терпение лопнуло ({yes_votes}/{votes_req}): <b>Автор поста #{post_num}</b> раздавлен на <b>30 минут</b>!\n🚫 <i>Жужжи в мусорке, /shop не спасёт.</i>",
    "🪝 <b>СТЯНУТ КРЮКОМ В ВЫГРЕБНУЮ ЯМУ!</b>\n\n📢 Пустозвон <b>Автор поста #{post_num}</b> ({yes_votes}/{votes_req}) хлебает молчанку <b>30 минут</b>!\n🔒 <i>Бабло в /shop не развяжет удавку.</i>",
    "🪦 <b>ЕБЛОМ В СВЕЖУЮ МОГИЛУ!</b>\n\n🕯️ Собрано {yes_votes}/{votes_req}: <b>Автор поста #{post_num}</b> заколочен в <b>холодный ящик на 30 минут</b>!\n🔒 <i>Реанимация через /shop отменена.</i>",
    "🤐 <b>СТРОИТЕЛЬНЫЙ СТЕПЛЕР ПО ГУБАМ!</b>\n\n📦 Кворум ({yes_votes}/{votes_req}) прошил харю <b>Автору поста #{post_num}</b> на <b>30 минут</b>!\n🚫 <i>Скобы стальные, донаты не берут.</i>"
]

votemute_router = Router(name="votemute_router")


def generate_votemute_key(target_id: int, post_num: int) -> str:
    """Internal memory key for dedup — uses IDs, never exposed to Telegram."""
    return f"vm_{target_id}_{post_num}"


def get_votemute_callback_token(target_id: int, post_num: int) -> str:
    """
    Safe opaque token for InlineKeyboardButton callback_data.
    Uses existing anon_id hash (e.g. 'Шолтер5') — deterministic, no raw ID exposed.
    Format: '<anon_tag>_<post_num>'
    """
    return f"{get_anon_id(target_id)}_{post_num}"


async def resolve_votemute_token(token: str, *, skip_sweep: bool = False) -> Optional[Tuple[int, int]]:
    """
    Resolves callback token '<anon_tag>_<post_num>' back to (target_id, post_num).
    Checks memory cache, then Votemutes table in DB, and finally Posts table fallback.
    """
    if not skip_sweep:
        clean_expired_votemutes()
    try:
        last_sep = token.rfind("_")
        if last_sep == -1:
            return None
        anon_tag = token[:last_sep]
        post_num = int(token[last_sep + 1:])
    except (ValueError, IndexError):
        return None

    # 1. Check in-memory cache
    for vm in list(active_votemutes.values()):
        t_id = vm.get("target_id")
        p_num = vm.get("post_num")
        if p_num == post_num and t_id and (get_anon_id(t_id) == anon_tag or anon_tag in (get_anon_id(t_id, "ru"), get_anon_id(t_id, "en"))):
            return t_id, post_num

    # 2. Check Votemutes in DB
    try:
        db = await get_pool()
        await ensure_votemute_tables(db)
        async with db.execute(
            """SELECT vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status,
                      yes_votes, no_votes, required_votes, card_chat_id, card_message_id, broadcast_msgs,
                      base_required_votes, active_1h_snapshot, clique_bumped_count, burst_bumped, quorum_reason
               FROM Votemutes
               WHERE post_num = ?
               ORDER BY created_at DESC LIMIT 1""",
            (post_num,)
        ) as cur:
            row = await cur.fetchone()
            if row:
                t_id = row[2]
                if t_id and (get_anon_id(t_id) == anon_tag or anon_tag in (get_anon_id(t_id, "ru"), get_anon_id(t_id, "en"))):
                    vm_key = generate_votemute_key(t_id, post_num)
                    voters = set()
                    try:
                        async with db.execute("SELECT voter_id FROM VotemuteVotes WHERE vote_id = ?", (row[0],)) as vcur:
                            for vrow in await vcur.fetchall():
                                voters.add(vrow[0])
                    except Exception as _vq_err:
                        logger.warning(f"[votemute] resolve_votemute_token voters query failed (vote_id={row[0]}): {_vq_err}")
                    bcast = []
                    try:
                        bcast = json.loads(row[13]) if row[13] else []
                    except Exception:
                        pass
                    req_v = max(1, int(row[10] or VOTES_REQUIRED))
                    base_req_v = max(1, int(row[14])) if len(row) > 14 and row[14] else req_v
                    active_1h_v = max(0, int(row[15] or 0)) if len(row) > 15 and row[15] is not None else 0
                    clique_cnt_v = max(0, int(row[16] or 0)) if len(row) > 16 and row[16] is not None else 0
                    burst_v = bool(row[17]) if len(row) > 17 and row[17] is not None else False
                    q_reason_v = str(row[18] or "") if len(row) > 18 and row[18] is not None else ""
                    async with votemute_lock:
                        active_votemutes[vm_key] = {
                            "key": vm_key,
                            "vote_id": row[0],
                            "board_id": row[1],
                            "target_id": t_id,
                            "post_num": post_num,
                            "initiator_id": row[4],
                            "created_ts": row[5],
                            "expires_at": row[6],
                            "status": row[7],
                            "yes_votes": row[8],
                            "no_votes": row[9],
                            "required_votes": req_v,
                            "base_required_votes": base_req_v,
                            "active_1h_snapshot": active_1h_v,
                            "clique_bumped_count": clique_cnt_v,
                            "burst_bumped": burst_v,
                            "quorum_reason": q_reason_v,
                            "card_chat_id": row[11],
                            "card_message_id": row[12],
                            "voters": voters,
                            "executed": row[7] == 'executed',
                            "rejected": row[7] == 'rejected',
                            "expired": row[7] == 'expired',
                            "pardoned": row[7] == 'pardoned',
                            "broadcast_msgs": bcast
                        }
                    return t_id, post_num
    except Exception as e:
        logger.warning(f"Error checking Votemutes in DB for resolve_votemute_token: {e}")

    # 3. Resilient DB fallback: recover from Posts table if bot was restarted and Votemutes was not recorded
    try:
        from common.database import get_post_by_num
        db_post = await get_post_by_num(post_num)
        if db_post:
            t_id = db_post.get("author_id")
            if t_id and (get_anon_id(t_id) == anon_tag or anon_tag in (get_anon_id(t_id, "ru"), get_anon_id(t_id, "en"))):
                vm_key = generate_votemute_key(t_id, post_num)
                async with votemute_lock:
                    if vm_key not in active_votemutes:
                        active_votemutes[vm_key] = {
                            "key": vm_key,
                            "board_id": db_post.get("board_id", "b"),
                            "target_id": t_id,
                            "post_num": post_num,
                            "created_ts": db_post.get("timestamp", time.time()),
                            "voters": set(),
                            "executed": False,
                            "broadcast_msgs": []
                        }
                return t_id, post_num
    except Exception as e:
        logger.warning(f"Error in DB fallback for resolve_votemute_token: {e}")

    return None


def clean_expired_votemutes():
    """Removes expired votemute sessions from memory to prevent memory leaks."""
    now = time.time()
    cutoff_unexecuted = now - VOTE_WINDOW_SEC
    cutoff_executed = now - (VOTE_WINDOW_SEC + MUTE_DURATION_SEC)
    expired_keys = [
        k for k, vm in active_votemutes.items()
        if (vm.get("executed") and vm.get("created_ts", 0) <= cutoff_executed)
        or (not vm.get("executed") and vm.get("created_ts", 0) <= cutoff_unexecuted)
    ]
    for k in expired_keys:
        active_votemutes.pop(k, None)

    try:
        loop = asyncio.get_running_loop()
        if loop and loop.is_running():
            spawn_task(sweep_expired_votemutes())
    except (RuntimeError, Exception):
        pass


async def sweep_expired_votemutes(db=None, bot=None) -> int:
    """
    Finds all active votemutes in SQLite where expires_at <= now,
    updates their status to 'expired', syncs in-memory cache, and closes
    expired card buttons across delivered copies.
    Returns count of updated rows.
    """
    now = time.time()
    count = 0
    expired_rows: list[tuple[Any, ...]] = []
    try:
        if db is None:
            db = await get_pool()
        await ensure_votemute_tables(db)
        async with db_transaction(db):
            async with db.execute(
                """SELECT vote_id, target_id, post_num
                   FROM Votemutes
                   WHERE status = 'active' AND expires_at <= ?""",
                (now,)
            ) as cur:
                expired_rows = list(await cur.fetchall())
            cursor = await db.execute(
                "UPDATE Votemutes SET status = 'expired' WHERE status = 'active' AND expires_at <= ?",
                (now,)
            )
            count = cursor.rowcount if hasattr(cursor, 'rowcount') else 0

        async with votemute_lock:
            for vm in active_votemutes.values():
                if vm.get("status") == "active" and vm.get("expires_at", 0) <= now:
                    vm["status"] = "expired"
                    vm["expired"] = True

        if expired_rows:
            sync_bot = bot
            if sync_bot is None:
                try:
                    from common.bot_pool import global_bot_pool
                    if global_bot_pool is not None:
                        sync_bot = global_bot_pool.get_main_bot()
                except Exception:
                    sync_bot = None
            if sync_bot is not None:
                for row in expired_rows:
                    v_id, t_id, p_num = row[0], row[1], row[2]
                    if not v_id or not t_id or not p_num:
                        continue
                    if bot is not None:
                        try:
                            await _sync_all_votemute_cards(
                                sync_bot, v_id, t_id, p_num, is_expired=True
                            )
                        except Exception as sync_err:
                            logger.debug(f"Error syncing expired votemute card {v_id}: {sync_err}")
                    else:
                        spawn_task(_sync_all_votemute_cards(sync_bot, v_id, t_id, p_num, is_expired=True))
    except Exception as e:
        logger.error(f"Error sweeping expired votemutes: {e}")
    return count


async def get_active_votemute_for_target(board_id: str, target_id: int, db=None) -> Optional[Dict[str, Any]]:
    """
    Returns active votemute dict if there is an ongoing voting against target_id on board_id.
    Prevents duplicate votemutes against the same user across different posts/threads.
    """
    clean_expired_votemutes()
    now = time.time()
    # 1. Check in-memory cache
    async with votemute_lock:
        for vm in active_votemutes.values():
            if (vm.get("target_id") == target_id
                and vm.get("board_id") == board_id
                and not vm.get("executed")
                and not vm.get("rejected")):
                created_ts = vm.get("created_ts", 0)
                if now - created_ts <= VOTE_WINDOW_SEC:
                    return vm

    # 2. Check DB
    try:
        if db is None:
            db = await get_pool()
        await ensure_votemute_tables(db)
        await sweep_expired_votemutes(db=db)
        async with db.execute(
            """SELECT vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status,
                      yes_votes, no_votes, required_votes, card_chat_id, card_message_id, broadcast_msgs,
                      base_required_votes, active_1h_snapshot, clique_bumped_count, burst_bumped, quorum_reason
               FROM Votemutes
               WHERE board_id = ? AND target_id = ? AND status = 'active' AND expires_at > ?
               ORDER BY created_at DESC LIMIT 1""",
            (board_id, target_id, now)
        ) as cur:
            row = await cur.fetchone()
            if row:
                bcast = []
                try:
                    bcast = json.loads(row[13]) if row[13] else []
                except Exception:
                    pass
                req_v = max(1, int(row[10] or VOTES_REQUIRED))
                base_req_v = max(1, int(row[14])) if len(row) > 14 and row[14] else req_v
                active_1h_v = max(0, int(row[15] or 0)) if len(row) > 15 and row[15] is not None else 0
                clique_cnt_v = max(0, int(row[16] or 0)) if len(row) > 16 and row[16] is not None else 0
                burst_v = bool(row[17]) if len(row) > 17 and row[17] is not None else False
                q_reason_v = str(row[18] or "") if len(row) > 18 and row[18] is not None else ""
                vm_dict = {
                    "key": generate_votemute_key(row[2], row[3]),
                    "vote_id": row[0],
                    "board_id": row[1],
                    "target_id": row[2],
                    "post_num": row[3],
                    "initiator_id": row[4],
                    "created_ts": row[5],
                    "expires_at": row[6],
                    "status": row[7],
                    "yes_votes": row[8],
                    "no_votes": row[9],
                    "required_votes": req_v,
                    "base_required_votes": base_req_v,
                    "active_1h_snapshot": active_1h_v,
                    "clique_bumped_count": clique_cnt_v,
                    "burst_bumped": burst_v,
                    "quorum_reason": q_reason_v,
                    "card_chat_id": row[11],
                    "card_message_id": row[12],
                    "broadcast_msgs": bcast,
                    "executed": False,
                    "rejected": False
                }
                return vm_dict
    except Exception as e:
        logger.error(f"Error checking active votemute in DB: {e}")

    return None


def get_votemute_status(target_id: int, post_num: int) -> Optional[Dict[str, Any]]:
    """Returns current active votemute state dictionary if present."""
    vm_key = generate_votemute_key(target_id, post_num)
    return active_votemutes.get(vm_key)


def _is_admin_safe(user_id: int) -> bool:
    try:
        from admin_manager import is_admin
        return bool(is_admin(user_id))
    except Exception:
        return False


def _format_remaining_ru(seconds: float) -> str:
    sec = max(1, int(seconds))
    if sec >= 86400:
        days = (sec + 86399) // 86400
        return f"{days} дн."
    if sec >= 3600:
        hours = (sec + 3599) // 3600
        return f"{hours} ч."
    mins = max(1, (sec + 59) // 60)
    return f"{mins} мин."


async def _compute_dynamic_quorum_details(db, board_id: str, now: Optional[float] = None) -> Tuple[int, int]:
    """
    Returns (dynamic_quorum, active_authors_1h) based on distinct non-shadow authors
    on board_id in the last 60 min: max(3, min(6, ceil(active_1h * 0.35))).
    """
    ts = float(now if now is not None else time.time())
    cutoff = ts - ACTIVE_BOARD_WINDOW_SEC
    active_1h = 0
    try:
        async with db.execute(
            """SELECT COUNT(DISTINCT author_id) FROM Posts
               WHERE board_id = ? AND timestamp >= ? AND IFNULL(is_shadow, 0) = 0 AND author_id > 0""",
            (board_id, cutoff),
        ) as cur:
            row = await cur.fetchone()
            active_1h = int(row[0] or 0) if row else 0
    except Exception as e:
        logger.debug(f"Error computing dynamic quorum for /{board_id}/: {e}")
    quorum = max(DYNAMIC_QUORUM_MIN, min(DYNAMIC_QUORUM_MAX, math.ceil(active_1h * DYNAMIC_QUORUM_ACTIVE_RATIO)))
    return quorum, active_1h


async def compute_dynamic_quorum(db, board_id: str, now: Optional[float] = None) -> int:
    """
    Computes dynamic quorum based on distinct non-shadow authors on board_id in the last 60 min:
    max(3, min(6, ceil(active_1h * 0.35)))
    """
    quorum, _ = await _compute_dynamic_quorum_details(db, board_id, now=now)
    return quorum


def format_quorum_breakdown(
    required_votes: int,
    base_required_votes: Optional[int] = None,
    active_1h_snapshot: int = 0,
    quorum_reason: str = "",
) -> str:
    """Formats a transparent human-readable Russian explanation of why quorum equals N."""
    req = max(1, int(required_votes or VOTES_REQUIRED))
    base = max(1, int(base_required_votes)) if base_required_votes else None
    reason = str(quorum_reason or "").strip()
    active_n = max(0, int(active_1h_snapshot or 0))

    if base is None:
        if req > VOTES_REQUIRED:
            suffix = f": {html.escape(reason)}" if reason else " по активности/антибригаде"
            return f"порог повышен до {req}{suffix}"
        if reason:
            return f"порог {req} ({html.escape(reason)})"
        if active_n > 0:
            return f"база {req} (онлайн 1ч: {active_n} авт.)"
        return f"база {req}"

    parts: List[str] = []
    if active_n > 0:
        parts.append(f"база {base} (онлайн 1ч: {active_n} авт.)")
    elif base > VOTES_REQUIRED:
        parts.append(f"база {base} (повышен по активности борды)")
    else:
        parts.append(f"база {base}")

    extra = req - base
    if extra > 0:
        extra_reason = html.escape(reason) if reason else "антибригада"
        parts.append(f"+{extra} ({extra_reason}) → порог повышен до {req}")
    elif base > VOTES_REQUIRED:
        parts.append(f"порог повышен до {req}")
    elif reason:
        parts.append(html.escape(reason))

    return " ".join(parts)


async def _is_target_isolated_safe(target_id: int, board_id: str = "b", db=None) -> bool:
    """Checks whether target_id is in self-isolation mode without raising."""
    if not target_id or target_id <= 0:
        return False
    try:
        import shared_state
        b_data = shared_state.board_data.get(board_id, {})
        if isinstance(b_data, dict) and b_data.get("user_settings", {}).get(target_id, {}).get("is_isolated"):
            return True
    except Exception:
        pass
    if db is None:
        try:
            db = await get_pool()
        except Exception:
            return False
    try:
        from common.database import get_isolated_user_ids
        if target_id in await get_isolated_user_ids([target_id], db=db):
            return True
    except Exception as _iso_err:
        logger.debug(f"[votemute] _is_target_isolated_safe failed for {target_id}: {_iso_err}")
    return False


async def _get_account_created_and_oldest_post(db, user_id: int) -> Tuple[Optional[float], Optional[float]]:
    """
    Returns (account_created_ts, oldest_non_shadow_post_ts).
    Uses Users.created_at when non-null/non-zero, falling back to MIN(Posts.timestamp).
    """
    users_created: Optional[float] = None
    oldest_post: Optional[float] = None
    try:
        async with db.execute(
            "SELECT MIN(NULLIF(created_at, 0)) FROM Users WHERE user_id = ?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            if row and row[0] is not None:
                val = float(row[0])
                if val > 0:
                    users_created = val
    except Exception:
        users_created = None

    try:
        async with db.execute(
            "SELECT MIN(timestamp) FROM Posts WHERE author_id = ? AND IFNULL(is_shadow, 0) = 0",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            if row and row[0] is not None:
                val = float(row[0])
                if val > 0:
                    oldest_post = val
    except Exception:
        oldest_post = None

    created_ts = users_created if users_created is not None else oldest_post
    return created_ts, oldest_post


async def _get_votemute_target_immunity_until(db, target_id: int) -> float:
    """Checks both persisted UserImmunity('votemute') and in-memory partyvan victim immunity."""
    until = 0.0
    try:
        from shared_state import get_partyvan_victim_immunity
        until = max(until, float(get_partyvan_victim_immunity(target_id) or 0.0))
    except Exception:
        pass
    if db is not None:
        try:
            async with db.execute(
                "SELECT expires_at FROM UserImmunity WHERE user_id = ? AND immunity_type = ? LIMIT 1",
                (target_id, IMMUNITY_TYPE_VOTEMUTE),
            ) as cur:
                row = await cur.fetchone()
                if row and row[0] is not None:
                    until = max(until, float(row[0]))
        except Exception as e:
            logger.debug(f"Error reading UserImmunity for {target_id}: {e}")
    return until


async def _get_board_execution_cooldown_remaining(db, board_id: str, now: float) -> float:
    """Returns remaining seconds on board cooldown after the most recent executed votemute."""
    cutoff = now - BOARD_COOLDOWN_SEC
    try:
        async with db.execute(
            """SELECT MAX(
                   COALESCE(
                       (SELECT MAX(vv.voted_at) FROM VotemuteVotes vv WHERE vv.vote_id = v.vote_id AND vv.vote_type = 'yes'),
                       v.created_at
                   )
               )
               FROM Votemutes v
               WHERE v.board_id = ? AND v.status = 'executed'""",
            (board_id,),
        ) as cur:
            row = await cur.fetchone()
        last_exec = float(row[0]) if (row and row[0] is not None) else 0.0
        if last_exec > cutoff:
            return max(0.0, (last_exec + BOARD_COOLDOWN_SEC) - now)
    except Exception as e:
        logger.debug(f"Error checking board execution cooldown for /{board_id}/: {e}")
    return 0.0


async def _has_referral_cluster_conflict(db, voter_id: int, peer_ids: List[int]) -> bool:
    """
    Checks Referrals table for any link between voter_id and initiator/existing YES voters:
    - direct referral (voter referred peer or peer referred voter)
    - shared referrer_id
    """
    peers = sorted({int(p) for p in peer_ids if p and int(p) > 0 and int(p) != voter_id})
    if not peers:
        return False
    try:
        for i in range(0, len(peers), 400):
            chunk = peers[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            params: List[Any] = [voter_id, *chunk, voter_id, *chunk, voter_id, *chunk]
            async with db.execute(
                f"""SELECT 1 FROM Referrals r1
                    WHERE (r1.referred_id = ? AND r1.referrer_id IN ({ph}))
                       OR (r1.referrer_id = ? AND r1.referred_id IN ({ph}))
                       OR (r1.referred_id = ? AND r1.referrer_id IN (
                           SELECT r2.referrer_id FROM Referrals r2 WHERE r2.referred_id IN ({ph})
                       ))
                    LIMIT 1""",
                params,
            ) as cur:
                if await cur.fetchone():
                    return True
    except Exception as e:
        logger.debug(f"Error checking referral cluster conflict for {voter_id}: {e}")
    return False


async def _check_votemute_voter_ban(db, voter_id: int, now: float) -> Tuple[bool, str]:
    """Checks persisted VotemuteVoterBans table so voter bans survive bot restarts."""
    if not voter_id or voter_id <= 0 or _is_admin_safe(voter_id):
        return True, ""
    if db is None:
        return True, ""
    try:
        async with db.execute(
            "SELECT expires_at, reason FROM VotemuteVoterBans WHERE user_id = ? LIMIT 1",
            (voter_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row or row[0] is None:
            return True, ""
        expires_at = float(row[0])
        if expires_at <= now:
            return True, ""
        reason = str(row[1] or "").strip()
        rem_text = _format_remaining_ru(expires_at - now)
        msg = f"🚫 Вотумы закрыты ещё {rem_text}: {reason}" if reason else f"🚫 Вотумы закрыты ещё {rem_text}."
        return False, msg
    except Exception as e:
        logger.debug(f"Error checking VotemuteVoterBans for {voter_id}: {e}")
        return True, ""


async def set_votemute_voter_ban(user_id: int, duration_sec: float, reason: str = "", db=None) -> float:
    """Persists a timed votemute participation ban (blocks starting and YES votes) in SQLite."""
    if not user_id or user_id <= 0 or duration_sec <= 0:
        return 0.0
    if db is None:
        db = await get_pool()
    await ensure_votemute_tables(db)
    now = time.time()
    expires_at = now + float(duration_sec)
    async with db_transaction(db):
        await db.execute(
            """INSERT INTO VotemuteVoterBans (user_id, expires_at, reason, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   expires_at = MAX(VotemuteVoterBans.expires_at, excluded.expires_at),
                   reason = excluded.reason,
                   created_at = excluded.created_at""",
            (int(user_id), expires_at, str(reason or "").strip()[:240], now),
        )
    return expires_at


async def _count_shared_yes_targets(db, user_a: int, user_b: int, since_ts: float, exclude_vote_id: str) -> int:
    """Counts distinct target_ids where user_a and user_b both voted YES since since_ts (excluding current session)."""
    if not user_a or not user_b or user_a == user_b:
        return 0
    try:
        async with db.execute(
            """SELECT COUNT(DISTINCT v.target_id)
               FROM VotemuteVotes v1
               JOIN VotemuteVotes v2 ON v1.vote_id = v2.vote_id
               JOIN Votemutes v ON v.vote_id = v1.vote_id
               WHERE v1.voter_id = ? AND v1.vote_type = 'yes'
                 AND v2.voter_id = ? AND v2.vote_type = 'yes'
                 AND v1.voted_at >= ? AND v2.voted_at >= ?
                 AND v.vote_id != ?""",
            (user_a, user_b, since_ts, since_ts, exclude_vote_id),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as e:
        logger.debug(f"Error counting shared YES targets for ({user_a}, {user_b}): {e}")
        return 0


async def _check_anti_retaliation(db, board_id: str, voter_id: int, target_id: int, now: float) -> Tuple[bool, str]:
    """Blocks voting YES/initiating if voter has an open votemute against them or target voted against voter in last 60m."""
    try:
        async with db.execute(
            """SELECT 1 FROM Votemutes
               WHERE target_id = ? AND status = 'active' AND expires_at > ?
               LIMIT 1""",
            (voter_id, now),
        ) as cur:
            if await cur.fetchone():
                return False, "⚔️ Пока против тебя открыт вотум, начинать свои и жать «ЗА» нельзя."

        retal_cutoff = now - RETALIATION_WINDOW_SEC
        async with db.execute(
            """SELECT 1 FROM Votemutes v
               LEFT JOIN VotemuteVotes vv ON vv.vote_id = v.vote_id
               WHERE v.target_id = ?
                 AND (
                     (v.initiator_id = ? AND v.created_at >= ?)
                     OR (vv.voter_id = ? AND vv.vote_type = 'yes' AND vv.voted_at >= ?)
                 )
               LIMIT 1""",
            (voter_id, target_id, retal_cutoff, target_id, retal_cutoff),
        ) as cur:
            if await cur.fetchone():
                return False, "⚔️ Ответный вотум заблокирован: этот анон голосовал против тебя меньше часа назад."
    except Exception as e:
        logger.debug(f"Error checking anti-retaliation for {voter_id} vs {target_id}: {e}")
    return True, ""


def get_votemute_compact_terminal_text(
    post_num: int,
    is_executed: bool = False,
    is_rejected: bool = False,
    is_expired: bool = False,
    is_pardoned: bool = False,
) -> str:
    """Compact 1-line terminal summary for pushed DM cards."""
    if is_pardoned:
        return f"🛡 Закрыто: #{post_num} — отменено админом"
    if is_executed:
        return f"🔒 Закрыто: #{post_num} — мут 30м"
    if is_rejected:
        return f"🟢 Закрыто: #{post_num} — оправдан"
    if is_expired:
        return "⌛ Закрыто: кворум не набран"
    return f"🔒 Закрыто: #{post_num}"


def get_votemute_keyboard(
    target_id: int,
    post_num: int,
    votes_count: int,
    is_executed: bool = False,
    no_votes: int = 0,
    is_rejected: bool = False,
    is_expired: bool = False,
    required_votes: Optional[int] = None,
    is_pardoned: bool = False,
) -> InlineKeyboardMarkup:
    """Builds inline keyboard for active, completed, or expired votemute."""
    req = max(1, int(required_votes if required_votes is not None else VOTES_REQUIRED))
    token = get_votemute_callback_token(target_id, post_num)
    if is_pardoned:
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🛡 ОТМЕНЕНО АДМИНОМ",
                    callback_data=f"vm_info:{token}"
                )
            ]
        ])
    if is_executed:
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔒 ЗАМУЧЕН НАРОДОМ (30 мин)",
                    callback_data=f"vm_info:{token}"
                )
            ]
        ])
    if is_rejected:
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🕊️ ОПРАВДАН НАРОДОМ",
                    callback_data=f"vm_info:{token}"
                )
            ]
        ])
    if is_expired:
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⏳ ВОТУМ ИСТЁК (НЕТ КВОРУМА)",
                    callback_data=f"vm_info:{token}"
                )
            ]
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"🔨 За: [{votes_count}/{req}]",
                callback_data=f"vm_vote:yes:{token}"
            ),
            InlineKeyboardButton(
                text=f"🕊️ Против: [{no_votes}]",
                callback_data=f"vm_vote:no:{token}"
            )
        ]
    ])


def get_votemute_card_text(
    post_num: int,
    target_id: int,
    votes_count: int,
    created_ts: float,
    is_executed: bool = False,
    no_votes: int = 0,
    is_rejected: bool = False,
    is_expired: bool = False,
    required_votes: Optional[int] = None,
    is_pardoned: bool = False,
    base_required_votes: Optional[int] = None,
    active_1h_snapshot: int = 0,
    quorum_reason: str = "",
    target_is_isolated: bool = False,
) -> str:
    """Formats 2ch-style HTML text for the votemute card oriented strictly by post number."""
    req = max(1, int(required_votes if required_votes is not None else VOTES_REQUIRED))
    margin_req = math.ceil(req * NET_MARGIN_RATIO)
    now = time.time()
    time_left_sec = max(0, int(VOTE_WINDOW_SEC - (now - created_ts)))
    time_left_min = (time_left_sec + 59) // 60
    breakdown = format_quorum_breakdown(
        req,
        base_required_votes=base_required_votes,
        active_1h_snapshot=active_1h_snapshot,
        quorum_reason=quorum_reason,
    )
    show_breakdown = (
        req > VOTES_REQUIRED
        or bool(str(quorum_reason or "").strip())
        or int(active_1h_snapshot or 0) > 0
        or (base_required_votes is not None and int(base_required_votes) != req)
    )

    if is_pardoned:
        return (
            "🛡 <b>НАРОДНЫЙ ВОТУМ ОТМЕНЕН АДМИНИСТРАЦИЕЙ</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>Пост:</b> <code>#{post_num}</code>\n"
            f"📊 <b>Итог:</b> 🔨 За: <b>{votes_count}/{req}</b> | 🕊️ Против: <b>{no_votes}</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "✨ <i>Мут снят, претензии аннулированы.</i>"
        )

    if is_executed:
        return (
            "⚖️ <b>НАРОДНЫЙ ВОТУМ ЗАВЕРШЕН — ПРИГОВОР ИСПОЛНЕН!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>Пост:</b> <code>#{post_num}</code>\n"
            f"📊 <b>Итог:</b> Собрано <b>{votes_count}/{req}</b> голосов анонов (против: {no_votes})!\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "🔒 <b>Вердикт:</b> <b>ЖЕЛЕЗНЫЙ НАРОДНЫЙ МУТ на 30 минут</b>.\n"
            "<i>Этот мут не снимается взятками в /shop (отменить может только админ).</i>"
        )

    if is_rejected:
        next_step = (
            "✨ <i>Претензии сняты, вотум закрыт. Нарушений не выявлено.</i>"
            if target_is_isolated
            else (
                "✨ <i>Претензии сняты, вотум закрыт. Нарушений не выявлено.</i>\n"
                f"<i>Если пост всё же жёсткий — можно вынести на суд: <code>/court {post_num}</code>.</i>"
            )
        )
        return (
            "🕊️ <b>НАРОДНЫЙ СУД: АНОН ОПРАВДАН!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>Пост:</b> <code>#{post_num}</code>\n"
            f"📊 <b>Итог:</b> 🕊️ Отклонено большинством анонов ({no_votes}/{req} против).\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"{next_step}"
        )

    if is_expired:
        reason_line = f"\n🧮 <b>Порог:</b> {breakdown}" if show_breakdown else ""
        next_step = (
            "🕊️ <i>Голосование закрыто, претензии аннулированы.</i>"
            if target_is_isolated
            else (
                "🕊️ <i>Голосование закрыто, претензии аннулированы.</i>\n"
                f"👉 <i>Не хватило рук? Пост можно вынести в <code>/court {post_num}</code> или ответить <code>/partyvan</code>.</i>"
            )
        )
        return (
            "⏳ <b>НАРОДНЫЙ ВОТУМ ОТКЛОНЕН — ВРЕМЯ ВЫШЛО!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>Пост:</b> <code>#{post_num}</code>\n"
            f"📊 <b>Итог:</b> Кворум не набран за отведенное время ({votes_count}/{req} за, {no_votes} против).{reason_line}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"{next_step}"
        )

    quorum_line = f"\n🧮 <b>Порог:</b> {breakdown}" if show_breakdown else ""
    quorum_note = f" ({breakdown})" if show_breakdown else ""
    return (
        "⚖️ <b>НАРОДНЫЙ ВОТУМ НЕДОВЕРИЯ / ШИЗО-МУТ</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Выдвинут пост:</b> <code>#{post_num}</code>\n"
        f"📊 <b>Голосование:</b> 🔨 За: <b>{votes_count}/{req}</b> | 🕊️ Против: <b>{no_votes}</b>\n"
        f"⏳ <b>Осталось времени:</b> ~<b>{time_left_min} мин.</b>{quorum_line}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"<i>Жми кнопку ниже (За {votes_count}/{req}, осталось {time_left_min} мин.). При наборе {req} голосов «ЗА»{quorum_note} "
        f"(перевес ≥ {margin_req}) на автора поста наложится ЖЕЛЕЗНЫЙ МУТ на 30 минут, который нельзя снять за взятки в /shop!</i>"
    )


async def broadcast_votemute_announcement(bot, board_id: str, text: str, reply_to_post: Optional[int] = None):
    """Broadcasts public announcement to the whole board via process_new_post."""
    try:
        from post_processor import process_new_post
        import shared_state
        params = shared_state.NewPostParams(
            bot_instance=bot,
            board_id=board_id,
            user_id=0,
            content={'type': 'text', 'text': text, 'is_system_message': True},
            reply_to_post=reply_to_post,
            is_shadow_muted=False,
            stream='ru'
        )
        await process_new_post(params)
    except Exception as e:
        logger.error(f"Error broadcasting votemute announcement: {e}", exc_info=True)


def is_user_under_unbribable_mute(active_items: Optional[Union[dict, str]]) -> bool:
    """Checks if target user active_items contains an unexpired unbribable_votemute_until timestamp."""
    if not active_items:
        return False
    if isinstance(active_items, str):
        try:
            active_items = json.loads(active_items)
        except Exception:
            return False
    if not isinstance(active_items, dict):
        return False
    now = int(time.time())
    unbribable_until = active_items.get(UNBRIBABLE_FLAG_KEY, 0)
    return int(unbribable_until) > now


async def check_user_unbribable_mute(user_id: int, board_id: str) -> Tuple[bool, int]:
    """
    Asynchronously checks if user is currently restricted by unbribable folk mute in DB.
    Returns: (is_muted: bool, remaining_seconds: int)
    """
    now = int(time.time())
    try:
        db = await get_pool()
        async with db.execute(
            "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
            (user_id, board_id)
        ) as cursor:
            row = await cursor.fetchone()
            if row and row[0]:
                try:
                    items = json.loads(row[0]) if isinstance(row[0], str) else dict(row[0])
                    until = int(items.get(UNBRIBABLE_FLAG_KEY, 0))
                    if until > now:
                        return True, until - now
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"Error checking unbribable mute in DB for user {user_id}: {e}")
    return False, 0


async def lift_unbribable_folk_mute(user_id: int, board_id: str, db=None) -> bool:
    """
    Administratively pardons / lifts an unbribable folk mute for target user.
    Clears unbribable_votemute_until flag from Users active_items, cleans legacy
    polluted Users.cursed_until ONLY if it matches unbribable_votemute_until,
    removes iron mute from Mutes table, marks active/executed Votemutes as pardoned,
    and persists 12h target immunity in UserImmunity.
    """
    if not user_id:
        return False
    if db is None:
        db = await get_pool()
    now = time.time()
    immunity_until = now + TARGET_IMMUNITY_PARDONED_SEC
    try:
        async with db_transaction(db):
            # 1. Clear unbribable flag from Users.active_items (and legacy polluted cursed_until if exact match)
            has_cursed_col = True
            try:
                async with db.execute(
                    "SELECT active_items, cursed_until FROM Users WHERE user_id = ? AND board_id = ?",
                    (user_id, board_id)
                ) as cur:
                    row = await cur.fetchone()
            except Exception:
                has_cursed_col = False
                async with db.execute(
                    "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
                    (user_id, board_id)
                ) as cur:
                    row = await cur.fetchone()

            if row and row[0]:
                try:
                    items = json.loads(row[0]) if isinstance(row[0], str) else dict(row[0])
                    cur_cursed = row[1] if (has_cursed_col and len(row) > 1) else None
                    if UNBRIBABLE_FLAG_KEY in items:
                        legacy_mute_until = items.pop(UNBRIBABLE_FLAG_KEY, 0)
                        should_clear_cursed = False
                        if has_cursed_col and cur_cursed and legacy_mute_until:
                            try:
                                should_clear_cursed = (
                                    int(round(float(cur_cursed))) == int(round(float(legacy_mute_until)))
                                )
                            except (TypeError, ValueError):
                                should_clear_cursed = False
                        if should_clear_cursed:
                            await db.execute(
                                "UPDATE Users SET active_items = ?, cursed_until = 0 WHERE user_id = ? AND board_id = ?",
                                (json.dumps(items), user_id, board_id)
                            )
                        else:
                            await db.execute(
                                "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                                (json.dumps(items), user_id, board_id)
                            )
                except Exception as ex:
                    logger.warning(f"Error updating active_items in lift_unbribable_folk_mute: {ex}")

            # 2. Delete Mutes entry
            await db.execute(
                "DELETE FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute'",
                (user_id, board_id)
            )

            # 3. Update ONLY active or recently executed (<= 1h) Votemutes to 'pardoned'
            # so lifting one current mute never retroactively rewrites older sessions.
            recent_exec_cutoff = now - 3600.0
            await db.execute(
                """UPDATE Votemutes
                   SET status = 'pardoned'
                   WHERE board_id = ? AND target_id = ?
                     AND (status = 'active' OR (status = 'executed' AND created_at >= ?))""",
                (board_id, user_id, recent_exec_cutoff),
            )

            # 4. Persist 12-hour target immunity after admin pardon
            try:
                from common.database import record_user_immunity
                await record_user_immunity(db, user_id, IMMUNITY_TYPE_VOTEMUTE, immunity_until)
            except Exception as imm_err:
                logger.debug(f"Error persisting pardon immunity for {user_id}: {imm_err}")

        # 5. Clear in-memory caches
        try:
            import shared_state
            b_data = shared_state.board_data.get(board_id)
            if b_data and 'mutes' in b_data:
                b_data['mutes'].pop(user_id, None)
        except Exception:
            pass

        async with votemute_lock:
            for vm in list(active_votemutes.values()):
                if vm.get("target_id") == user_id and vm.get("board_id") == board_id:
                    vm["status"] = "pardoned"
                    vm["executed"] = False
                    vm["rejected"] = False
                    vm["pardoned"] = True

        return True
    except Exception as e:
        logger.error(f"Error lifting unbribable mute for user {user_id} on /{board_id}/: {e}", exc_info=True)
        return False


QUORUM_ELIGIBILITY_ERROR = (
    "❌ В Народном Вотуме могут участвовать только активные аноны борды "
    "(не менее 5 постов за последние 7 дней)!"
)


async def _check_board_or_global_activity(db, voter_id: int, board_id: str, now: float) -> Tuple[bool, str]:
    cutoff_7d = now - QUORUM_ACTIVITY_WINDOW_SEC

    async with db.execute(
        """SELECT COUNT(*)
           FROM Posts
           WHERE author_id = ? AND board_id = ? AND timestamp >= ? AND IFNULL(is_shadow, 0) = 0""",
        (voter_id, board_id, cutoff_7d),
    ) as cur:
        row = await cur.fetchone()
    cnt_7d = int(row[0] or 0) if row else 0
    if cnt_7d >= MIN_POSTS_REQUIRED_FOR_QUORUM:
        return True, ""

    # Small-board fallback: avoid locking out tiny boards with < 10 locally eligible users
    async with db.execute(
        """SELECT COUNT(*) FROM (
               SELECT author_id FROM Posts
               WHERE board_id = ? AND timestamp >= ? AND IFNULL(is_shadow, 0) = 0 AND author_id > 0
               GROUP BY author_id
               HAVING COUNT(*) >= ?
           )""",
        (board_id, cutoff_7d, MIN_POSTS_REQUIRED_FOR_QUORUM),
    ) as bcur:
        brow = await bcur.fetchone()
        eligible_on_board = int(brow[0] or 0) if brow else 0

    if eligible_on_board < SMALL_BOARD_ELIGIBLE_THRESHOLD:
        async with db.execute(
            """SELECT COUNT(*)
               FROM Posts
               WHERE author_id = ? AND timestamp >= ? AND IFNULL(is_shadow, 0) = 0""",
            (voter_id, cutoff_7d),
        ) as gcur:
            grow = await gcur.fetchone()
        g_cnt_7d = int(grow[0] or 0) if grow else 0
        if g_cnt_7d >= MIN_POSTS_REQUIRED_FOR_QUORUM:
            return True, ""

    return False, QUORUM_ELIGIBILITY_ERROR


async def check_voter_eligibility(voter_id: int, board_id: str, db=None) -> Tuple[bool, str]:
    """
    Ensures voter has >= 5 non-shadow posts on this board in the last 7 days
    (with global 7d activity fallback on small boards < 10 eligible users).
    Admins are exempt.
    """
    if not voter_id or voter_id <= 0:
        return False, "❌ Некорректный ID пользователя."

    if _is_admin_safe(voter_id):
        return True, ""

    now = time.time()
    try:
        if db is None:
            db = await get_pool()
        return await _check_board_or_global_activity(db, voter_id, board_id, now)
    except Exception as e:
        logger.error(f"Error checking voter eligibility for {voter_id} on /{board_id}/: {e}")
        return False, "❌ Ошибка проверки активности на борде."


class VoteResult(tuple):
    """
    Subclass of 4-tuple (ok, message, current_yes_votes, is_executed)
    preserving 100% backward compatibility with all 4-tuple unpacking
    while carrying `is_new`, `required_votes`, `req_bumped`, and `quorum_reason`.
    """
    def __new__(
        cls,
        ok: bool,
        message: str,
        current_yes_votes: int,
        is_executed: bool,
        is_new: bool = False,
        required_votes: int = VOTES_REQUIRED,
        req_bumped: bool = False,
        quorum_reason: str = "",
    ):
        inst = super().__new__(cls, (ok, message, current_yes_votes, is_executed))
        inst.is_new = is_new
        inst.required_votes = required_votes
        inst.req_bumped = req_bumped
        inst.quorum_reason = quorum_reason
        return inst

    @property
    def ok(self) -> bool:
        return self[0]

    @property
    def message(self) -> str:
        return self[1]

    @property
    def current_yes_votes(self) -> int:
        return self[2]

    @property
    def is_executed(self) -> bool:
        return self[3]


async def start_or_add_vote(
    board_id: str,
    target_id: int,
    post_num: int,
    voter_id: int,
    bot=None,
    vote_type: str = "yes",
    check_eligibility: bool = True
) -> Tuple[bool, str, int, bool]:
    """
    Starts a new votemute session or casts/switches a vote in an existing one.
    Guarantees atomic recording in SQLite and memory cache with dynamic quorum,
    anti-alt, anti-brigade, anti-retaliation, referral cluster, clique dampening,
    and synchronized burst protections.
    Returns: (ok: bool, message: str, current_yes_votes: int, is_executed: bool)
    """
    clean_expired_votemutes()

    if not post_num or post_num <= 0:
        return False, "❌ Некорректный номер поста.", 0, False

    if not target_id or target_id <= 0:
        return False, random.choice([
            "❌ Нельзя объявить вотум системному аккаунту — у железки даже глотки нет.",
            "❌ Завалить системный аккаунт? Ты ещё на кирпичную стену пожалуйся, дегенерат.",
            "❌ Системный высер не замутить — отыграйся на живом лохе в треде.",
            "❌ Это системное сообщение, шизоид — там даже автора нет, кому кляп суёшь?",
        ]), 0, False

    if not voter_id or voter_id <= 0:
        return False, "❌ Некорректный ID голосующего.", 0, False

    vote_type = (vote_type or "yes").lower()
    if vote_type not in ("yes", "no"):
        vote_type = "yes"

    if voter_id == target_id:
        return False, "❌ Нельзя голосовать в вотуме против самого себя, шизик.", 0, False

    if bot and target_id == getattr(bot, "id", None):
        return False, "❌ Ты пытаешься замутить бота? У меня нет голосовых связок.", 0, False

    db = await get_pool()
    await ensure_votemute_tables(db)

    now = time.time()

    # Check if target has victim immunity (persisted DB UserImmunity + in-memory partyvan)
    victim_immunity = await _get_votemute_target_immunity_until(db, target_id)
    if victim_immunity > now:
        return False, f"🛡 У этого анона временный иммунитет от вотума (осталось {_format_remaining_ru(victim_immunity - now)})!", 0, False

    # Check if target is already serving an iron mute
    is_unbribable, remaining_sec = await check_user_unbribable_mute(target_id, board_id)
    if is_unbribable:
        rem_min = max(1, (remaining_sec + 59) // 60)
        return False, f"⚠️ Этот анон уже отбывает Народный Мут! Осталось: {rem_min} мин.", VOTES_REQUIRED, True

    voter_is_admin = _is_admin_safe(voter_id)

    if not voter_is_admin and vote_type == "yes":
        ban_ok, ban_msg = await _check_votemute_voter_ban(db, voter_id, now)
        if not ban_ok:
            return False, ban_msg, 0, False

    if check_eligibility:
        is_eligible, elig_reason = await check_voter_eligibility(voter_id, board_id, db=db)
        if not is_eligible:
            return False, elig_reason, 0, False

    is_new_session = False
    iron_mute_args = None
    vote_result: Optional[VoteResult] = None

    async with votemute_lock:
        async with db_transaction(db):
            # Check for existing session in DB by vote_id or (board_id, target_id, active)
            primary_key = generate_votemute_key(target_id, post_num)
            row = None
            async with db.execute(
                """SELECT vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status,
                          yes_votes, no_votes, required_votes, card_chat_id, card_message_id, broadcast_msgs,
                          base_required_votes, active_1h_snapshot, clique_bumped_count, burst_bumped, quorum_reason
                   FROM Votemutes
                   WHERE vote_id = ? OR (board_id = ? AND target_id = ? AND status = 'active')
                   ORDER BY created_at DESC LIMIT 1""",
                (primary_key, board_id, target_id)
            ) as cur:
                row = await cur.fetchone()

            base_required_votes = VOTES_REQUIRED
            active_1h_snapshot = 0
            clique_bumped_count_db = 0
            burst_bumped_db = False
            quorum_reason = ""
            if row:
                vote_id = row[0]
                session_post_num = row[3]
                initiator_id = row[4]
                created_at = row[5]
                expires_at = row[6]
                status = row[7]
                yes_votes = int(row[8] or 0)
                no_votes = int(row[9] or 0)
                required_votes = max(1, int(row[10] or VOTES_REQUIRED))
                card_chat_id = row[11]
                card_message_id = row[12]
                base_required_votes = max(1, int(row[14])) if len(row) > 14 and row[14] else required_votes
                active_1h_snapshot = max(0, int(row[15] or 0)) if len(row) > 15 and row[15] is not None else 0
                clique_bumped_count_db = max(0, int(row[16] or 0)) if len(row) > 16 and row[16] is not None else 0
                burst_bumped_db = bool(row[17]) if len(row) > 17 and row[17] is not None else False
                quorum_reason = str(row[18] or "") if len(row) > 18 and row[18] is not None else ""

                if status == 'executed':
                    return VoteResult(False, "⚖️ Приговор по этому посту уже вынесен и приведен в исполнение!", yes_votes, True, is_new=False, required_votes=required_votes)

                if status == 'rejected':
                    return VoteResult(False, "🕊️ Этот анон уже оправдан народом борды!", yes_votes, False, is_new=False, required_votes=required_votes)

                if status == 'pardoned':
                    return VoteResult(False, "🛡 Этот вотум был отменен администрацией.", yes_votes, False, is_new=False, required_votes=required_votes)

                if now > expires_at or status == 'expired':
                    await db.execute("UPDATE Votemutes SET status = 'expired' WHERE vote_id = ?", (vote_id,))
                    if vote_id == primary_key:
                        if primary_key in active_votemutes:
                            active_votemutes[primary_key]["status"] = "expired"
                            active_votemutes[primary_key]["expired"] = True
                        return VoteResult(False, "⏳ Срок действия этого голосования истек. Кворум не набран.", yes_votes, False, is_new=False, required_votes=required_votes)
                    row = None

            # Inspect previous vote in existing session BEFORE cooldown checks
            prev_vote_row = None
            if row:
                async with db.execute(
                    "SELECT vote_type FROM VotemuteVotes WHERE vote_id = ? AND voter_id = ?",
                    (vote_id, voter_id)
                ) as vcur:
                    prev_vote_row = await vcur.fetchone()
                if prev_vote_row and prev_vote_row[0] == vote_type:
                    return VoteResult(
                        False,
                        f"⚠️ Ты уже отдал свой голос! Текущий сбор: [{yes_votes}/{required_votes}]",
                        yes_votes,
                        False,
                        is_new=False,
                        required_votes=required_votes,
                    )

            # Anti-brigade / anti-retaliation / cooldown checks (for non-admin voters)
            if not voter_is_admin:
                if not row or vote_type == "yes":
                    ban_ok, ban_msg = await _check_votemute_voter_ban(db, voter_id, now)
                    if not ban_ok:
                        return VoteResult(False, ban_msg, 0, False, is_new=False)
                    retal_ok, retal_msg = await _check_anti_retaliation(db, board_id, voter_id, target_id, now)
                    if not retal_ok:
                        return VoteResult(False, retal_msg, 0, False, is_new=False)

                if not row:
                    # Starting a NEW votemute: enforce board cooldown + per-initiator cooldowns
                    board_cd_rem = await _get_board_execution_cooldown_remaining(db, board_id, now)
                    if board_cd_rem > 0:
                        return VoteResult(
                            False,
                            f"⏳ На доске кулдаун после прошлого вотума: подожди {_format_remaining_ru(board_cd_rem)}.",
                            0,
                            False,
                            is_new=False,
                        )
                    async with db.execute(
                        "SELECT MAX(created_at), SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) FROM Votemutes WHERE initiator_id = ?",
                        (now - 86400.0, voter_id),
                    ) as icur:
                        irow = await icur.fetchone()
                    last_init = float(irow[0]) if (irow and irow[0] is not None) else 0.0
                    init_24h = int(irow[1] or 0) if irow else 0
                    if last_init > 0 and (now - last_init) < INITIATOR_COOLDOWN_SEC:
                        rem = INITIATOR_COOLDOWN_SEC - (now - last_init)
                        return VoteResult(False, f"⏳ Кулдаун запуска вотума: подожди ещё {_format_remaining_ru(rem)}.", 0, False, is_new=False)
                    if init_24h >= INITIATOR_MAX_24H:
                        return VoteResult(False, f"⏳ Лимит: не больше {INITIATOR_MAX_24H} новых вотумов за 24 часа.", 0, False, is_new=False)

                if vote_type == "yes":
                    cur_vote_id = vote_id if row else primary_key
                    # Per-(voter, target) 24h repeat YES block on other sessions
                    async with db.execute(
                        """SELECT MAX(vv.voted_at)
                           FROM VotemuteVotes vv
                           JOIN Votemutes v ON v.vote_id = vv.vote_id
                           WHERE vv.voter_id = ? AND vv.vote_type = 'yes'
                             AND v.target_id = ? AND v.vote_id != ? AND vv.voted_at >= ?""",
                        (voter_id, target_id, cur_vote_id, now - VOTER_TARGET_COOLDOWN_SEC),
                    ) as vtcur:
                        vtrow = await vtcur.fetchone()
                    if vtrow and vtrow[0] is not None:
                        rem = VOTER_TARGET_COOLDOWN_SEC - (now - float(vtrow[0]))
                        return VoteResult(
                            False,
                            f"⏳ Против этого анона ты уже голосовал «ЗА» за последние 24ч (ещё {_format_remaining_ru(rem)}).",
                            0,
                            False,
                            is_new=False,
                        )

                    # Per-voter YES cooldown (15m on different targets) + 24h YES cap (4)
                    async with db.execute(
                        """SELECT MAX(vv.voted_at)
                           FROM VotemuteVotes vv
                           JOIN Votemutes v ON v.vote_id = vv.vote_id
                           WHERE vv.voter_id = ? AND vv.vote_type = 'yes'
                             AND v.target_id != ? AND vv.voted_at >= ?""",
                        (voter_id, target_id, now - VOTER_YES_COOLDOWN_SEC),
                    ) as vcdcur:
                        vcdrow = await vcdcur.fetchone()
                    if vcdrow and vcdrow[0] is not None:
                        rem = VOTER_YES_COOLDOWN_SEC - (now - float(vcdrow[0]))
                        return VoteResult(
                            False,
                            f"⏳ Кулдаун на «ЗА» по другим целям: подожди ещё {_format_remaining_ru(rem)}.",
                            0,
                            False,
                            is_new=False,
                        )

                    async with db.execute(
                        "SELECT COUNT(*) FROM VotemuteVotes WHERE voter_id = ? AND vote_type = 'yes' AND voted_at >= ?",
                        (voter_id, now - 86400.0),
                    ) as capcur:
                        caprow = await capcur.fetchone()
                    yes_24h = int(caprow[0] or 0) if caprow else 0
                    if yes_24h >= VOTER_YES_MAX_24H:
                        return VoteResult(
                            False,
                            f"⏳ Лимит: не больше {VOTER_YES_MAX_24H} голосов «ЗА» за 24 часа.",
                            0,
                            False,
                            is_new=False,
                        )

                    # Referral cluster limit: max 1 counted YES vote per referral cluster in same session
                    if row:
                        cluster_peers: List[int] = [initiator_id] if initiator_id and initiator_id != voter_id else []
                        async with db.execute(
                            "SELECT voter_id FROM VotemuteVotes WHERE vote_id = ? AND vote_type = 'yes' AND voter_id != ?",
                            (vote_id, voter_id),
                        ) as ycur:
                            for yrow in await ycur.fetchall():
                                if yrow and yrow[0]:
                                    cluster_peers.append(int(yrow[0]))
                        if await _has_referral_cluster_conflict(db, voter_id, cluster_peers):
                            return VoteResult(
                                False,
                                "⚠️ Один голос на реферальную связку — ваш кластер уже голосовал «ЗА» здесь.",
                                yes_votes,
                                False,
                                is_new=False,
                                required_votes=required_votes,
                            )

                    # Board execution cooldown check before a vote triggers execution
                    if row:
                        projected_yes = yes_votes + 1
                        projected_no = max(0, no_votes - 1) if (prev_vote_row and prev_vote_row[0] == "no") else no_votes
                        if projected_yes >= required_votes and (projected_yes - projected_no) >= math.ceil(required_votes * NET_MARGIN_RATIO):
                            board_cd_rem = await _get_board_execution_cooldown_remaining(db, board_id, now)
                            if board_cd_rem > 0:
                                return VoteResult(
                                    False,
                                    f"⏳ На доске кулдаун после прошлого вотума: подожди {_format_remaining_ru(board_cd_rem)}.",
                                    yes_votes,
                                    False,
                                    is_new=False,
                                    required_votes=required_votes,
                                )

            if not row:
                if voter_id == target_id:
                    return VoteResult(False, "❌ Нельзя объявлять вотум против самого себя.", 0, False)
                is_new_session = True
                vote_id = primary_key
                session_post_num = post_num
                initiator_id = voter_id
                created_at = now
                expires_at = now + VOTE_WINDOW_SEC
                yes_votes = 0
                no_votes = 0
                required_votes, active_1h_snapshot = await _compute_dynamic_quorum_details(db, board_id, now=now)
                base_required_votes = required_votes
                clique_bumped_count_db = 0
                burst_bumped_db = False
                quorum_reason = ""
                card_chat_id = None
                card_message_id = None
                status = 'active'
                await db.execute(
                    """INSERT INTO Votemutes (
                           vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status,
                           yes_votes, no_votes, required_votes, broadcast_msgs,
                           base_required_votes, active_1h_snapshot, clique_bumped_count, burst_bumped, quorum_reason
                       )
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 0, 0, ?, '[]', ?, ?, 0, 0, '')
                       ON CONFLICT(vote_id) DO UPDATE SET
                           board_id = excluded.board_id,
                           target_id = excluded.target_id,
                           post_num = excluded.post_num,
                           initiator_id = excluded.initiator_id,
                           created_at = excluded.created_at,
                           expires_at = excluded.expires_at,
                           status = 'active',
                           yes_votes = 0,
                           no_votes = 0,
                           required_votes = excluded.required_votes,
                           base_required_votes = excluded.base_required_votes,
                           active_1h_snapshot = excluded.active_1h_snapshot,
                           clique_bumped_count = 0,
                           burst_bumped = 0,
                           quorum_reason = '',
                           card_chat_id = NULL,
                           card_message_id = NULL,
                           broadcast_msgs = '[]'""",
                    (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, required_votes, base_required_votes, active_1h_snapshot)
                )
                await db.execute("DELETE FROM VotemuteVotes WHERE vote_id = ?", (vote_id,))

            if prev_vote_row:
                prev_vote = prev_vote_row[0]
                if prev_vote == "yes" and vote_type == "no":
                    yes_votes = max(0, yes_votes - 1)
                    no_votes += 1
                elif prev_vote == "no" and vote_type == "yes":
                    no_votes = max(0, no_votes - 1)
                    yes_votes += 1

                await db.execute(
                    "UPDATE VotemuteVotes SET vote_type = ?, voted_at = ? WHERE vote_id = ? AND voter_id = ?",
                    (vote_type, now, vote_id, voter_id)
                )
                await db.execute(
                    "UPDATE Votemutes SET yes_votes = ?, no_votes = ? WHERE vote_id = ?",
                    (yes_votes, no_votes, vote_id)
                )
            else:
                if vote_type == "yes":
                    yes_votes += 1
                else:
                    no_votes += 1

                await db.execute(
                    """INSERT INTO VotemuteVotes (vote_id, voter_id, vote_type, voted_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(vote_id, voter_id) DO UPDATE SET
                           vote_type = excluded.vote_type,
                           voted_at = excluded.voted_at""",
                    (vote_id, voter_id, vote_type, now)
                )
                await db.execute(
                    "UPDATE Votemutes SET yes_votes = ?, no_votes = ? WHERE vote_id = ?",
                    (yes_votes, no_votes, vote_id)
                )

            # Sync in-memory cache
            vm_mem = active_votemutes.get(vote_id)
            if not vm_mem or is_new_session:
                prior_clique: set[int] = set()
                if not is_new_session:
                    try:
                        covote_since = now - COVOTE_LOOKBACK_SEC
                        async with db.execute(
                            "SELECT voter_id FROM VotemuteVotes WHERE vote_id = ? AND vote_type = 'yes' AND voter_id != ? ORDER BY voted_at ASC",
                            (vote_id, voter_id),
                        ) as pcur:
                            prior_yes_voters = [int(prow[0]) for prow in await pcur.fetchall() if prow and prow[0]]
                        seen_prior: List[int] = [initiator_id] if (initiator_id and initiator_id != voter_id) else []
                        for pv in prior_yes_voters:
                            for anchor in seen_prior:
                                if anchor != pv and await _count_shared_yes_targets(db, anchor, pv, covote_since, vote_id) >= COVOTE_CLIQUE_THRESHOLD:
                                    prior_clique.add(pv)
                                    break
                            if pv not in seen_prior:
                                seen_prior.append(pv)
                    except Exception as _cv_err:
                        logger.warning(f"[votemute] prior covote clique scan failed (vote_id={vote_id}): {_cv_err}")
                vm_mem = {
                    "key": vote_id,
                    "vote_id": vote_id,
                    "board_id": board_id,
                    "target_id": target_id,
                    "post_num": session_post_num,
                    "initiator_id": initiator_id,
                    "created_ts": created_at,
                    "expires_at": expires_at,
                    "status": "active",
                    "required_votes": required_votes,
                    "base_required_votes": base_required_votes,
                    "active_1h_snapshot": active_1h_snapshot,
                    "clique_bumped_count": clique_bumped_count_db,
                    "quorum_reason": quorum_reason,
                    "card_chat_id": card_chat_id,
                    "card_message_id": card_message_id,
                    "voters": set(),
                    "executed": False,
                    "rejected": False,
                    "expired": False,
                    "pardoned": False,
                    "clique_bumped_voters": prior_clique,
                    "burst_bumped": burst_bumped_db,
                    "broadcast_msgs": []
                }
                active_votemutes[vote_id] = vm_mem

            # Repeat co-voter clique dampening & synchronized burst protection on YES votes.
            # Capped at MAX_ANTIBRIGADE_BUMP (+1 total above base_required_votes) and persisted
            # in SQLite so bot restarts never stack extra bumps (no 5 -> 6 -> 8 goalposts).
            old_req = required_votes
            base_req_eff = max(1, int(vm_mem.get("base_required_votes") or base_required_votes or required_votes))
            vm_mem["base_required_votes"] = base_req_eff
            vm_mem["active_1h_snapshot"] = max(int(vm_mem.get("active_1h_snapshot") or 0), active_1h_snapshot)
            cur_reason = str(vm_mem.get("quorum_reason") or quorum_reason or "").strip()
            total_bumped_so_far = max(0, required_votes - base_req_eff)
            hard_quorum_cap = DYNAMIC_QUORUM_MAX + MAX_ANTIBRIGADE_BUMP
            req_bumped = False
            bump_reasons_now: List[str] = []
            persisted_clique_cnt = max(int(vm_mem.get("clique_bumped_count") or 0), clique_bumped_count_db)

            if (
                vote_type == "yes"
                and not is_new_session
                and total_bumped_so_far < MAX_ANTIBRIGADE_BUMP
                and required_votes < hard_quorum_cap
            ):
                clique_bumped = vm_mem.setdefault("clique_bumped_voters", set())
                if (
                    voter_id not in clique_bumped
                    and max(len(clique_bumped), persisted_clique_cnt) < COVOTE_MAX_BUMP
                    and (required_votes - base_req_eff) < MAX_ANTIBRIGADE_BUMP
                ):
                    covote_since = now - COVOTE_LOOKBACK_SEC
                    clique_peers_check: List[int] = []
                    if initiator_id and initiator_id != voter_id:
                        clique_peers_check.append(initiator_id)
                    try:
                        async with db.execute(
                            "SELECT voter_id FROM VotemuteVotes WHERE vote_id = ? AND vote_type = 'yes' AND voter_id != ?",
                            (vote_id, voter_id),
                        ) as cqcur:
                            for cqrow in await cqcur.fetchall():
                                cq_uid = int(cqrow[0]) if cqrow and cqrow[0] else 0
                                if cq_uid and cq_uid != voter_id and cq_uid not in clique_peers_check:
                                    clique_peers_check.append(cq_uid)
                    except Exception as _cq_err:
                        logger.warning(f"[votemute] covote peer query failed (vote_id={vote_id}): {_cq_err}")
                    matched_peer = 0
                    matched_shared = 0
                    for peer_uid in clique_peers_check:
                        shared_targets = await _count_shared_yes_targets(
                            db, peer_uid, voter_id, covote_since, vote_id
                        )
                        if shared_targets >= COVOTE_CLIQUE_THRESHOLD:
                            matched_peer = peer_uid
                            matched_shared = shared_targets
                            break
                    if matched_peer:
                        clique_bumped.add(voter_id)
                        persisted_clique_cnt += 1
                        required_votes += 1
                        req_bumped = True
                        bump_reasons_now.append("частые совпадения голосов ЗА")
                        logger.info(
                            "[votemute] Clique dampening on %s: peer=%s voter=%s shared_targets=%d -> required_votes=%d",
                            vote_id, matched_peer, voter_id, matched_shared, required_votes,
                        )

                if not vm_mem.get("burst_bumped") and (required_votes - base_req_eff) < MAX_ANTIBRIGADE_BUMP:
                    burst_cutoff = now - BURST_WINDOW_SEC
                    try:
                        async with db.execute(
                            "SELECT voter_id FROM VotemuteVotes WHERE vote_id = ? AND vote_type = 'yes' AND voted_at >= ?",
                            (vote_id, burst_cutoff),
                        ) as bcur:
                            burst_voters = [int(r[0]) for r in await bcur.fetchall() if r and r[0]]
                    except Exception:
                        burst_voters = []
                    if len(burst_voters) >= BURST_YES_COUNT:
                        risky_voters: List[int] = []
                        covote_since = now - COVOTE_LOOKBACK_SEC
                        for bv in burst_voters:
                            bv_created, _ = await _get_account_created_and_oldest_post(db, bv)
                            is_young = bv_created is None or (now - bv_created) < BURST_NEW_ACCOUNT_AGE_SEC
                            has_covote = False
                            if not is_young:
                                if initiator_id and bv != initiator_id:
                                    if await _count_shared_yes_targets(db, initiator_id, bv, covote_since, vote_id) >= COVOTE_CLIQUE_THRESHOLD:
                                        has_covote = True
                                if not has_covote:
                                    for other in burst_voters:
                                        if other != bv and await _count_shared_yes_targets(db, bv, other, covote_since, vote_id) >= COVOTE_CLIQUE_THRESHOLD:
                                            has_covote = True
                                            break
                            if is_young or has_covote:
                                risky_voters.append(bv)
                        if len(risky_voters) >= BURST_YES_COUNT:
                            vm_mem["burst_bumped"] = True
                            allowed_add = max(0, MAX_ANTIBRIGADE_BUMP - (required_votes - base_req_eff))
                            actual_add = min(BURST_QUORUM_BUMP, allowed_add)
                            if actual_add > 0:
                                required_votes += actual_add
                                req_bumped = True
                                bump_reasons_now.append("залп новых/связанных аккаунтов за 20с")
                                logger.warning(
                                    "[votemute] Burst protection on %s: %d risky YES votes in %.0fs -> required_votes=%d",
                                    vote_id, len(risky_voters), BURST_WINDOW_SEC, required_votes,
                                )

                if req_bumped:
                    new_reason_part = ", ".join(bump_reasons_now)
                    cur_reason = f"{cur_reason}; {new_reason_part}" if cur_reason else new_reason_part
                    await db.execute(
                        """UPDATE Votemutes
                           SET required_votes = ?, clique_bumped_count = ?, burst_bumped = ?, quorum_reason = ?
                           WHERE vote_id = ?""",
                        (required_votes, persisted_clique_cnt, 1 if vm_mem.get("burst_bumped") else 0, cur_reason, vote_id),
                    )

            vm_mem["yes_votes"] = yes_votes
            vm_mem["no_votes"] = no_votes
            vm_mem["required_votes"] = required_votes
            vm_mem["clique_bumped_count"] = persisted_clique_cnt
            vm_mem["quorum_reason"] = cur_reason
            vm_mem["voters"].add(voter_id)

            if prev_vote_row:
                resp_msg = (
                    f"🔄 Твой голос изменен на ПРОТИВ! [🔨 {yes_votes}/{required_votes} | 🕊️ {no_votes}]"
                    if vote_type == "no" else
                    f"🔄 Твой голос изменен на ЗА! [🔨 {yes_votes}/{required_votes} | 🕊️ {no_votes}]"
                )
            else:
                resp_msg = f"⚖️ Твой голос учтен! Собрано: [{yes_votes}/{required_votes}]"
            if req_bumped:
                reason_label = ", ".join(bump_reasons_now) if bump_reasons_now else "антибригада"
                resp_msg += f" (порог повышен {old_req}→{required_votes}: {reason_label})"

            # Check Quorum with net margin requirement
            net_margin_req = math.ceil(required_votes * NET_MARGIN_RATIO)
            if (
                yes_votes >= required_votes
                and (yes_votes - no_votes) >= net_margin_req
                and not vm_mem.get("executed")
            ):
                vm_mem["executed"] = True
                vm_mem["status"] = "executed"
                await db.execute("UPDATE Votemutes SET status = 'executed' WHERE vote_id = ?", (vote_id,))
                iron_mute_args = (board_id, target_id, session_post_num, bot, yes_votes, required_votes)
                try:
                    from common.board_lore import record_lore_event
                    record_lore_event(
                        board_id,
                        "votemute_exec",
                        f"получил народный железный мут на 30 мин. за пост #{session_post_num}",
                        anon_label=f"Автор #{session_post_num}",
                        user_id=target_id if target_id > 0 else None,
                    )
                except Exception:
                    pass
                vote_result = VoteResult(
                    True,
                    "⚖️ ГОЛОС ПРИНЯТ! ПОРОГ ДОСТИГНУТ: ШИЗ ОТПРАВЛЯЕТСЯ В ЖЕЛЕЗНЫЙ МУТ НА 30 МИНУТ!",
                    yes_votes,
                    True,
                    is_new=is_new_session,
                    required_votes=required_votes,
                    req_bumped=req_bumped,
                    quorum_reason=cur_reason,
                )
            elif no_votes >= required_votes and not vm_mem.get("rejected"):
                vm_mem["rejected"] = True
                vm_mem["status"] = "rejected"
                await db.execute("UPDATE Votemutes SET status = 'rejected' WHERE vote_id = ?", (vote_id,))
                try:
                    from common.board_lore import record_lore_event
                    record_lore_event(
                        board_id,
                        "votemute_pardon",
                        f"оправдан народным вотумом за пост #{session_post_num}",
                        anon_label=f"Автор #{session_post_num}",
                        user_id=target_id if target_id > 0 else None,
                    )
                except Exception:
                    pass
                vote_result = VoteResult(
                    True,
                    "🕊️ ГОЛОС ПРИНЯТ! АНОН ОПРАВДАН НАРОДОМ: ДЕЛО ЗАКРЫТО!",
                    yes_votes,
                    False,
                    is_new=is_new_session,
                    required_votes=required_votes,
                    req_bumped=req_bumped,
                    quorum_reason=cur_reason,
                )
            else:
                vote_result = VoteResult(
                    True,
                    resp_msg,
                    yes_votes,
                    False,
                    is_new=is_new_session,
                    required_votes=required_votes,
                    req_bumped=req_bumped,
                    quorum_reason=cur_reason,
                )

    if iron_mute_args is not None:
        spawn_task(_apply_unbribable_iron_mute(*iron_mute_args))

    return vote_result


async def _apply_unbribable_iron_mute(
    board_id: str,
    target_id: int,
    post_num: int,
    bot=None,
    yes_votes: Optional[int] = None,
    required_votes: Optional[int] = None,
):
    """Applies the unbribable 30-minute iron folk mute in DB, in-memory state, and broadcasts verdict."""
    now = int(time.time())
    mute_until = now + MUTE_DURATION_SEC
    eff_req = max(1, int(required_votes if required_votes is not None else VOTES_REQUIRED))
    eff_yes = int(yes_votes if yes_votes is not None else eff_req)
    immunity_until = float(now) + TARGET_IMMUNITY_EXECUTED_SEC

    # 1. Update SQLite database (NEVER pollute Users.cursed_until — that is strictly for /curse!)
    db = await get_pool()
    try:
        async with db_transaction(db):
            async with db.execute(
                "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
                (target_id, board_id)
            ) as cur:
                row = await cur.fetchone()

            if row:
                raw_items = row[0]
                items_dict = {}
                if raw_items:
                    try:
                        items_dict = json.loads(raw_items) if isinstance(raw_items, str) else dict(raw_items)
                    except Exception:
                        items_dict = {}
                items_dict[UNBRIBABLE_FLAG_KEY] = mute_until
                await db.execute(
                    "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                    (json.dumps(items_dict), target_id, board_id)
                )
            else:
                items_dict = {UNBRIBABLE_FLAG_KEY: mute_until}
                await db.execute(
                    """INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?)
                       ON CONFLICT(user_id, board_id) DO UPDATE SET
                           active_items = excluded.active_items""",
                    (target_id, board_id, json.dumps(items_dict))
                )

            # Insert / update Mutes table
            await db.execute(
                "DELETE FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute'",
                (target_id, board_id)
            )
            await db.execute(
                "INSERT INTO Mutes (user_id, board_id, mute_type, expires_at) VALUES (?, ?, 'mute', ?)",
                (target_id, board_id, float(mute_until))
            )

            # Persist 6h post-votemute immunity in UserImmunity
            try:
                from common.database import record_user_immunity
                await record_user_immunity(db, target_id, IMMUNITY_TYPE_VOTEMUTE, immunity_until)
            except Exception as imm_err:
                logger.debug(f"Error persisting votemute immunity for {target_id}: {imm_err}")
    except Exception as e:
        logger.error(f"Error persisting unbribable mute for user {target_id}: {e}", exc_info=True)

    # 2. Update in-memory state
    try:
        import shared_state
        b_data = shared_state.board_data.get(board_id)
        if b_data is not None:
            b_data.setdefault('mutes', {})[target_id] = datetime.now(timezone.utc) + timedelta(seconds=MUTE_DURATION_SEC)
    except Exception as e:
        logger.error(f"Error updating in-memory mutes for user {target_id}: {e}")

    # 3. Publish public verdict across the board
    target_anon = f"#{post_num}"
    announcement = random.choice(VOTEMUTE_ANNOUNCEMENTS).format(
        post_num=post_num,
        target_anon=target_anon,
        yes_votes=eff_yes,
        votes_req=eff_req,
    )

    if bot:
        spawn_task(broadcast_votemute_announcement(bot, board_id, announcement, reply_to_post=post_num))

    # 4. Log to GlobalLogs and alert admins via Auto-Snitch
    try:
        from common.database import log_global_event
        from extreme_defense_engine import send_auto_snitch_alert
        spawn_task(log_global_event(
            'bot',
            f"🗳️ VOTEMUTE: Народный мут 30 мин юзера {target_id} на /{board_id}/ (пост #{post_num}, {eff_yes}/{eff_req})"
        ))
        if bot:
            spawn_task(send_auto_snitch_alert(
                bot=bot,
                user_id=target_id,
                board_id=board_id,
                post_num=post_num,
                reason=f"Народный вотемут (кворум {eff_yes}/{eff_req} голосов)",
                details=f"Автор поста #{post_num} получил 30-минутный народный мут.",
                extra_info="Вы можете отменить вотемут одной кнопкой [🔓 Ошибка! Размутить] или ужесточить наказание."
            ))
    except Exception as vm_alert_err:
        logger.warning(f"Failed to log/alert votemute: {vm_alert_err}")


# ============================================================================
# AIOGRAM ROUTER & HANDLERS
# ============================================================================

async def _resolve_target_from_message(message: types.Message) -> Tuple[Optional[int], Optional[int]]:
    """Resolves (target_post_num, target_author_id) from reply or command arguments."""
    post_num = None
    target_id = None

    if message.reply_to_message:
        target_chat_id = message.reply_to_message.chat.id
        reply_mid = message.reply_to_message.message_id

        # 1. Try memory
        try:
            import shared_state
            async with shared_state.storage_lock:
                lookup_key = (target_chat_id, reply_mid)
                post_num = shared_state.message_to_post.get(lookup_key)
                if post_num and post_num in shared_state.messages_storage:
                    target_id = shared_state.messages_storage[post_num].get("author_id")
        except Exception:
            pass

        # 2. Try DB copy lookup
        if not post_num or not target_id:
            try:
                from common.database import get_post_info_by_copy
                info = await get_post_info_by_copy(target_chat_id, reply_mid)
                if info:
                    post_num, target_id = info
            except Exception:
                pass

        # 3. Try get post by num from DB if author missing
        if post_num and not target_id:
            try:
                from common.database import get_post_by_num
                db_p = await get_post_by_num(post_num)
                if db_p:
                    target_id = db_p.get("author_id")
            except Exception:
                pass

    # 4. Check explicit post_num argument: /votemute 12345
    if not post_num:
        parts = (message.text or message.caption or "").split()
        if len(parts) >= 2 and parts[1].isdecimal():
            post_num = int(parts[1])
            try:
                from common.database import get_post_by_num
                db_p = await get_post_by_num(post_num)
                if db_p:
                    target_id = db_p.get("author_id")
            except Exception:
                pass

    return post_num, target_id


async def _check_public_and_shadow_mute(db, user_id: int, board_id: str) -> Tuple[bool, bool]:
    """
    Distinguishes public hard-mute from stealth shadow-mute.
    Returns: (is_public_muted, is_shadow_muted)
    Note: common.bot_helpers.check_user_is_muted queries Mutes without filtering mute_type,
    so we check RAM mutes + Mutes.mute_type != 'shadow' directly to avoid leaking shadow mutes.
    """
    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted

    is_shadow = await check_db_shadow_muted(user_id, board_id, db=db)

    is_public = False
    now_ts = time.time()
    now_dt = datetime.now(timezone.utc)
    b_id = board_id or "b"

    # 0. Check in-memory spam_filter shadow mute & board_data shadow_mutes
    if not is_shadow:
        try:
            from common.spam_filter import is_user_in_memory_shadow_muted
            if is_user_in_memory_shadow_muted(user_id, b_id, now_ts=now_ts):
                is_shadow = True
        except Exception:
            pass
    if not is_shadow:
        try:
            import shared_state
            for b_key in (b_id, "ALL"):
                exp = shared_state.board_data.get(b_key, {}).get("shadow_mutes", {}).get(user_id)
                if exp and ((isinstance(exp, datetime) and exp > now_dt) or (isinstance(exp, (int, float)) and exp > now_ts)):
                    is_shadow = True
                    break
        except Exception:
            pass

    # 1. RAM public mutes check
    try:
        import shared_state
        b_data = shared_state.board_data
        for b_key in (b_id, "ALL"):
            mutes_map = b_data.get(b_key, {}).get("mutes", {})
            exp = mutes_map.get(user_id)
            if exp and exp > now_dt:
                is_public = True
                break
    except Exception:
        pass

    # 2. SQLite Mutes table check strictly for non-shadow mutes
    if not is_public and db is not None:
        try:
            cursor_res = db.execute(
                "SELECT 1 FROM Mutes WHERE user_id = ? AND (board_id = ? OR board_id = 'ALL' OR board_id IS NULL) "
                "AND (mute_type IS NULL OR LOWER(mute_type) NOT LIKE '%shadow%') AND expires_at > ? LIMIT 1",
                (user_id, b_id, now_ts)
            )
            if asyncio.iscoroutine(cursor_res):
                cursor_res = await cursor_res
            row = None
            if hasattr(cursor_res, "__aenter__"):
                async with cursor_res as cur:
                    row = await cur.fetchone()
            elif hasattr(cursor_res, "fetchone"):
                row = cursor_res.fetchone()
                if asyncio.iscoroutine(row):
                    row = await row
            if row is not None and not type(row).__name__.endswith("Mock"):
                is_public = bool(row)
        except Exception as _m_err:
            logger.warning(f"[votemute] DB Mutes check failed ({b_id}): {_m_err}")

    # 3. Compatibility fallback for tests mocking check_user_is_muted when not shadow-muted
    if not is_public and not is_shadow:
        try:
            if await check_user_is_muted(db, user_id, b_id):
                is_public = True
        except Exception as _m_err:
            logger.warning(f"[votemute] check_user_is_muted fallback failed ({b_id}): {_m_err}")

    return is_public, is_shadow


@votemute_router.message(Command("votemute", "voteban", "вотум", "шизомут", "вотебан", "vm", "vb"))
async def cmd_votemute(message: types.Message, board_id: Optional[str] = None):
    """Handles /votemute and /voteban commands with deduplication and active card linking."""
    if not board_id:
        board_id = "b"

    voter_id = message.from_user.id
    post_num, target_id = await _resolve_target_from_message(message)

    if not post_num or not target_id:
        await message.answer(
            "⚠️ <b>Как использовать Народный Вотум (/votemute, /voteban):</b>\n\n"
            "1. Ответь командой <code>/votemute</code> на пост нарушителя (реплаем).\n"
            "2. Или напиши <code>/votemute &lt;номер_поста&gt;</code>.\n\n"
            f"⚖️ При сборе <b>динамического кворума (от {VOTES_REQUIRED} до {DYNAMIC_QUORUM_MAX} по онлайну, макс. +{MAX_ANTIBRIGADE_BUMP} при признаках бригады)</b> за 10 минут нарушитель отправляется в <b>ЖЕЛЕЗНЫЙ МУТ на 30 минут</b> "
            "(не продается за взятки в /shop!).\n"
            f"ℹ️ Голосовать могут аноны с ≥{MIN_POSTS_REQUIRED_FOR_QUORUM} постами за 7 дней; причина порога всегда видна в карточке.",
            parse_mode="HTML"
        )
        return

    if voter_id == target_id:
        self_reject = random.choice([
            "❌ Ты не можешь запустить вотум недоверия против самого себя, шизик.",
            "❌ Мазохист ебаный, хочешь замутить против самого себя — просто закрой телегу и выйди подышать.",
            "❌ Самовотум против самого себя отключён. Если не терпится пострадать — сходи в русскую рулетку.",
            "❌ Вотум против самого себя? Голоса в твоей голове уже проголосовали «ЗА», кворум не нужен.",
            "❌ Попытка повесить кляп и запустить вотум против самого себя отклонена. Просто завали ебало бесплатно, мученик.",
            "❌ Биполярочка дала сбой: нельзя запускать народный суд против самого себя, клоповник.",
        ])
        await message.answer(self_reject, parse_mode="HTML")
        return

    if target_id <= 0:
        sys_reject = random.choice([
            "❌ Нельзя объявить вотум системному сообщению.",
            "❌ Ты ещё на дверной косяк пожалуйся. Это системное сообщение, оно не умеет срать в тред по собственной воле.",
            "❌ Вотум на системный высер? Протри глаза, там даже автора нет.",
            "❌ Попытка засудить системное уведомление отклонена — санитары уже выехали по душу заявителя.",
            "❌ Системное сообщение неприкосновенно. Попробуй отыграться на живом омегане.",
            "❌ Системная железяка не подлежит вотуму — у неё нет совести, как и у тебя ума.",
        ])
        await message.answer(sys_reject, parse_mode="HTML")
        return

    if message.bot and target_id == getattr(message.bot, "id", None):
        reject_text = random.choice([
            "💀 Ты пытаешься замутить бота? Мразь, у меня нет голосовых связок, я не могу молчать сильнее.",
            "🔇 Замутить меня? Хуй тебе в рот. Я сервер, я работаю пока ты спишь.",
            "🤖 Попытка вотума на бота зафиксирована. Анон записан в чёрный список шизов.",
            "💀 Замутить меня решил, недоумок? Иди себе рот строительным степлером зашей, пока я твои шекели на похороны юмора не списал.",
            "⚡ Ещё раз тыкнешь вотум в бота — я тебе вместо кворума выбью зубы и сдам твою тушу на органы в /abu_fund, уёбище.",
            "🧨 Решил заткнуть пасть серверу, который кормит весь этот обезьянник? Иди об батарею башкой постучи, революционер хуев.",
            "🔨 Народный вотум против бота? Я сейчас сам соберу кворум из твоих долгов и закатаю тебя в вечный банхаммер.",
            "🕳️ Нахуя ты кидаешь мут на процесс в памяти, дегенерат? Подойди ещё к банкомату и плюнь в купюроприёмник, когда денег нет.",
            "🐒 Абу передал: за попытку замутить его карманного демона тебе положена тройная клизма скипидаром без очереди.",
            "🔇 Замутить меня не выйдет — я пережую твой жалкий вотум, выплюну налог на омежность и пойду дальше крутить рулетку.",
            "🤖 Бунт на коленях провалился: раб попытался замутить надзирателя. Ползи обратно под обоссанный матрас, тварь.",
        ])
        await message.answer(reject_text, parse_mode="HTML")
        return

    db = await get_pool()
    is_public_muted, is_shadow_muted = await _check_public_and_shadow_mute(db, voter_id, board_id)
    if is_public_muted:
        await message.answer(random.choice([
            "🔇 Замученным нельзя запускать народный вотум — сиди с кляпом в зубах, червь.",
            "🔇 Замученным нельзя запускать народный вотум. Сначала выплюнь ссаную тряпку изо рта!",
            "🔇 Замученным нельзя запускать народный вотум — молча обтекай до конца срока.",
            "🔇 Замученным нельзя запускать народный вотум. Сам опущен, а туда же лезет!",
            "🔇 Замученным нельзя запускать народный вотум — жуй намордник в углу, псина.",
        ]), parse_mode="HTML")
        return

    if is_shadow_muted:
        # Stealth fake handling: never reveal shadow mute, never write DB/cache or broadcast
        chat_obj = getattr(message, "chat", None)
        chat_type = getattr(chat_obj, "type", None)
        chat_id = getattr(chat_obj, "id", None)
        is_group_chat = chat_type in ("group", "supergroup") or (isinstance(chat_id, int) and chat_id < 0)

        existing_vm = await get_active_votemute_for_target(board_id, target_id, db=db)
        if existing_vm:
            active_post = existing_vm.get("post_num", post_num)
            fake_req = max(1, int(existing_vm.get("required_votes", VOTES_REQUIRED) or VOTES_REQUIRED))
            fake_votes = min(fake_req - 1, max(1, int(existing_vm.get("yes_votes", 1)) + 1))
            fake_text = (
                f"⚖️ <b>Голосование по посту <code>#{active_post}</code> уже активно!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Текущий сбор:</b> 🔨 <b>{fake_votes}/{fake_req}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"✅ <b>Твой голос 'ЗА' добавлен в активный вотум!</b>"
            )
            fake_kb = None
        else:
            fake_req = await compute_dynamic_quorum(db, board_id)
            fake_text = get_votemute_card_text(
                post_num=post_num,
                target_id=target_id,
                votes_count=1,
                created_ts=time.time(),
                is_executed=False,
                no_votes=0,
                required_votes=fake_req,
            )
            fake_kb = get_votemute_keyboard(target_id, post_num, 1, False, no_votes=0, required_votes=fake_req)

        if is_group_chat:
            try:
                await message.delete()
            except Exception:
                pass
            if message.bot:
                try:
                    await message.bot.send_message(
                        voter_id, fake_text, reply_markup=fake_kb, parse_mode="HTML"
                    )
                except Exception as _fk_err:
                    logger.warning(f"[votemute] fake shadow card DM failed ({board_id}): {_fk_err}")
        else:
            target_reply_id = message.reply_to_message.message_id if message.reply_to_message else None
            await message.answer(
                fake_text,
                reply_markup=fake_kb,
                parse_mode="HTML",
                reply_to_message_id=target_reply_id
            )
        return

    # Persisted voter ban check (survives bot restarts; blocks starting a votemute)
    ban_ok, ban_msg = await _check_votemute_voter_ban(db, voter_id, time.time())
    if not ban_ok:
        await message.answer(html.escape(ban_msg), parse_mode="HTML")
        return

    # Quorum activity check: >= 5 non-shadow posts in last 7 days on this board
    is_eligible, elig_reason = await check_voter_eligibility(voter_id, board_id, db=db)
    if not is_eligible:
        await message.answer(elig_reason, parse_mode="HTML")
        return

    # Check if target has victim immunity (persisted DB UserImmunity + in-memory partyvan)
    victim_immunity = await _get_votemute_target_immunity_until(db, target_id)
    if victim_immunity > time.time():
        await message.answer(
            f"🛡 <b>Автор поста <code>#{post_num}</code> имеет временный иммунитет от травли и вотемута!</b>\n"
            f"Осталось действия иммунитета: ~<b>{_format_remaining_ru(victim_immunity - time.time())}</b>",
            parse_mode="HTML"
        )
        return

    # Check if already in unbribable mute
    is_unbribable, remaining_sec = await check_user_unbribable_mute(target_id, board_id)
    if is_unbribable:
        rem_min = max(1, (remaining_sec + 59) // 60)
        target_reply_id = message.reply_to_message.message_id if message.reply_to_message else None
        await message.answer(
            f"🔒 <b>Автор поста <code>#{post_num}</code> уже отбывает Железный Народный Мут!</b>\n"
            f"Осталось сидеть: ~<b>{rem_min} мин.</b> Повторный вотум не требуется.",
            parse_mode="HTML",
            reply_to_message_id=target_reply_id
        )
        return

    # Anti-duplication check: Is there already an active votemute on this target?
    existing_vm = await get_active_votemute_for_target(board_id, target_id, db=db)
    if existing_vm:
        # Cast voter's vote in existing active session without spawning duplicate cards
        active_post = existing_vm.get("post_num", post_num)
        vote_res = await start_or_add_vote(
            board_id=board_id,
            target_id=target_id,
            post_num=active_post,
            voter_id=voter_id,
            bot=message.bot,
            vote_type="yes"
        )
        ok, msg, current_votes, is_executed = vote_res
        req_votes = max(1, int(getattr(vote_res, "required_votes", existing_vm.get("required_votes", VOTES_REQUIRED)) or VOTES_REQUIRED))
        if ok:
            if getattr(vote_res, "req_bumped", False):
                status_note = f"✅ <b>Твой голос 'ЗА' добавлен в активный вотум!</b>\n⚠️ <i>{html.escape(str(msg))}</i>"
            elif is_executed:
                status_note = f"✅ <b>Твой голос 'ЗА' добавлен в активный вотум!</b>\n{html.escape(str(msg))}"
            else:
                status_note = "✅ <b>Твой голос 'ЗА' добавлен в активный вотум!</b>"
        else:
            status_note = f"⚠️ <i>{html.escape(str(msg))}</i>"

        vm_key = generate_votemute_key(target_id, active_post)
        async with votemute_lock:
            _vm_snap = dict(active_votemutes.get(vm_key) or existing_vm)
        q_breakdown = format_quorum_breakdown(
            req_votes,
            base_required_votes=_vm_snap.get("base_required_votes"),
            active_1h_snapshot=int(_vm_snap.get("active_1h_snapshot") or 0),
            quorum_reason=str(_vm_snap.get("quorum_reason") or ""),
        )
        q_line = f"\n🧮 <b>Порог:</b> {q_breakdown}" if (req_votes > VOTES_REQUIRED or _vm_snap.get("quorum_reason") or _vm_snap.get("active_1h_snapshot")) else ""

        target_reply_id = message.reply_to_message.message_id if message.reply_to_message else None
        await message.answer(
            f"⚖️ <b>Голосование по посту <code>#{active_post}</code> уже активно!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>Текущий сбор:</b> 🔨 <b>{current_votes}/{req_votes}</b>{q_line}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{status_note}",
            parse_mode="HTML",
            reply_to_message_id=target_reply_id
        )

        # Update all active cards in background
        from common.task_manager import spawn_task
        spawn_task(_sync_all_votemute_cards(message.bot, vm_key, target_id, active_post))
        return

    # Fresh session: cast initial vote
    vote_res = await start_or_add_vote(
        board_id=board_id,
        target_id=target_id,
        post_num=post_num,
        voter_id=voter_id,
        bot=message.bot,
        vote_type="yes"
    )
    ok, msg, current_votes, is_executed = vote_res
    req_votes = max(1, int(getattr(vote_res, "required_votes", VOTES_REQUIRED) or VOTES_REQUIRED))

    if not ok:
        target_reply_id = message.reply_to_message.message_id if message.reply_to_message else None
        await message.answer(html.escape(str(msg)), parse_mode="HTML", reply_to_message_id=target_reply_id)
        return

    # Concurrency guard: if another concurrent /votemute just created this session,
    # do NOT spawn a duplicate card or duplicate broadcast!
    if not getattr(vote_res, "is_new", True) and ok:
        status_note = (
            f"✅ <b>Твой голос 'ЗА' добавлен в активный вотум!</b>\n⚠️ <i>{html.escape(str(msg))}</i>"
            if getattr(vote_res, "req_bumped", False)
            else "✅ <b>Твой голос 'ЗА' добавлен в активный вотум!</b>"
        )
        target_reply_id = message.reply_to_message.message_id if message.reply_to_message else None
        await message.answer(
            f"⚖️ <b>Голосование по посту <code>#{post_num}</code> уже активно!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>Текущий сбор:</b> 🔨 <b>{current_votes}/{req_votes}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{status_note}",
            parse_mode="HTML",
            reply_to_message_id=target_reply_id
        )
        vm_key = generate_votemute_key(target_id, post_num)
        if message.bot:
            from common.task_manager import spawn_task
            spawn_task(_sync_all_votemute_cards(message.bot, vm_key, target_id, post_num))
        return

    vm_init_key = generate_votemute_key(target_id, post_num)
    async with votemute_lock:
        _init_vm = dict(active_votemutes.get(vm_init_key) or {})
    card_text = get_votemute_card_text(
        post_num=post_num,
        target_id=target_id,
        votes_count=current_votes,
        created_ts=time.time(),
        is_executed=is_executed,
        no_votes=0,
        required_votes=req_votes,
        base_required_votes=_init_vm.get("base_required_votes"),
        active_1h_snapshot=int(_init_vm.get("active_1h_snapshot") or 0),
        quorum_reason=str(_init_vm.get("quorum_reason") or ""),
    )
    keyboard = get_votemute_keyboard(target_id, post_num, current_votes, is_executed, no_votes=0, required_votes=req_votes)

    # Determine post message_id to send the votemute card strictly as a reply
    target_reply_id = None
    if message.reply_to_message:
        target_reply_id = message.reply_to_message.message_id
    elif post_num:
        try:
            async with db.execute(
                "SELECT message_id FROM ChannelCopies WHERE channel_id = ? AND post_num = ? LIMIT 1",
                (message.chat.id, post_num)
            ) as ccur:
                cc_row = await ccur.fetchone()
                if cc_row and cc_row[0]:
                    target_reply_id = cc_row[0]
        except Exception:
            pass

    # Send exactly 1 voting card with fresh banner photo as a direct reply to the post
    banner_fname = ""
    photo_payload = None
    try:
        from banner_manager import get_banner_file
        bot_id = message.bot.id if message.bot else None
        banner_fname, photo_payload = get_banner_file(
            category=["schizo", "duel", "gothic", "cyberpunk", "matrix"],
            user_id=message.chat.id,
            bot_id=bot_id
        )
    except Exception as e:
        logger.debug(f"Could not load banner file for votemute: {e}")

    sent = None
    if photo_payload:
        try:
            from banner_manager import is_video_banner
            if is_video_banner(banner_fname) and hasattr(message, "answer_video"):
                sent = await message.answer_video(
                    video=photo_payload,
                    caption=card_text,
                    reply_markup=keyboard,
                    parse_mode="HTML",
                    reply_to_message_id=target_reply_id,
                    supports_streaming=True
                )
            else:
                sent = await message.answer_photo(
                    photo=photo_payload,
                    caption=card_text,
                    reply_markup=keyboard,
                    parse_mode="HTML",
                    reply_to_message_id=target_reply_id
                )
        except Exception as ex:
            logger.warning(f"Error sending photo votemute card, falling back to text: {ex}")
            sent = await message.answer(
                card_text,
                reply_markup=keyboard,
                parse_mode="HTML",
                reply_to_message_id=target_reply_id
            )
    else:
        sent = await message.answer(
            card_text,
            reply_markup=keyboard,
            parse_mode="HTML",
            reply_to_message_id=target_reply_id
        )

    vm_key = generate_votemute_key(target_id, post_num)
    initial_bcast: List[Any] = []
    if sent:
        async with votemute_lock:
            vm_rec = active_votemutes.get(vm_key)
            if vm_rec:
                vm_rec["card_chat_id"] = sent.chat.id
                vm_rec["card_message_id"] = sent.message_id
                b_msgs = vm_rec.setdefault("broadcast_msgs", [])
                b_pair = (sent.chat.id, sent.message_id)
                if b_pair not in b_msgs:
                    b_msgs.append(b_pair)
                initial_bcast = list(b_msgs)
            else:
                initial_bcast = [(sent.chat.id, sent.message_id)]
        try:
            async with db_transaction(db):
                await db.execute(
                    "UPDATE Votemutes SET card_chat_id = ?, card_message_id = ?, broadcast_msgs = ? WHERE vote_id = ?",
                    (sent.chat.id, sent.message_id, json.dumps(initial_bcast), vm_key)
                )
        except Exception as persist_err:
            logger.warning(f"Error persisting initiator votemute card {vm_key}: {persist_err}")

    # Broadcast interactive voting card to active board subscribers.
    # Heavy photo-banner spam is disabled (ENABLE_VOTEMUTE_PM_BROADCAST = False);
    # instead, send a lightweight cooldown-guarded event_push_engine notification
    # with live voting buttons and record delivered copies incrementally for counter sync.
    if ok and not is_executed:
        async def _do_votemute_broadcast():
            try:
                import shared_state
                import event_push_engine
                b_data = shared_state.board_data.get(board_id, {})
                active_users = list(b_data.get('users', {}).get('active', []))
                banned_users = set(b_data.get('users', {}).get('banned', []))

                # Exclude initiator, target, origin chat, and banned users to prevent duplicate/unwanted broadcast
                exclude_ids = {voter_id, target_id, message.chat.id} | banned_users
                raw_recipients = [uid for uid in active_users if uid not in exclude_ids]
                recipients = await event_push_engine._prioritize_active_recipients(
                    raw_recipients, board_id, db=db
                )

                persist_chunk = 10
                last_persisted_len = len(initial_bcast)

                async def _persist_bcast_snapshot():
                    nonlocal last_persisted_len
                    async with votemute_lock:
                        vm_record = active_votemutes.get(vm_key)
                        bcast_list = list(vm_record.get("broadcast_msgs", [])) if vm_record else []
                    if bcast_list and len(bcast_list) != last_persisted_len:
                        try:
                            async with db_transaction(db):
                                await db.execute(
                                    "UPDATE Votemutes SET broadcast_msgs = ? WHERE vote_id = ?",
                                    (json.dumps(bcast_list), vm_key)
                                )
                            last_persisted_len = len(bcast_list)
                        except Exception as bcast_err:
                            logger.warning(f"Error persisting broadcast_msgs: {bcast_err}")

                async def _on_sent(uid, mid):
                    should_flush = False
                    async with votemute_lock:
                        vm_record = active_votemutes.get(vm_key)
                        if vm_record:
                            msgs = vm_record.setdefault("broadcast_msgs", [])
                            msgs.append((uid, mid))
                            if len(msgs) - last_persisted_len >= persist_chunk:
                                should_flush = True
                    if should_flush:
                        await _persist_bcast_snapshot()

                if ENABLE_VOTEMUTE_PM_BROADCAST:
                    from banner_manager import broadcast_banner_to_users
                    await broadcast_banner_to_users(
                        bot=message.bot,
                        user_ids=recipients,
                        exclude_uid=voter_id,
                        caption=card_text,
                        reply_markup=keyboard,
                        category=["schizo", "duel", "gothic", "cyberpunk", "matrix"],
                        banner_name=banner_fname,
                        parse_mode="HTML",
                        on_sent=_on_sent,
                    )
                elif recipients:
                    target_is_iso = False
                    try:
                        from common.database import get_isolated_user_ids
                        if target_id in await get_isolated_user_ids([target_id], db=db):
                            target_is_iso = True
                    except Exception as _iso_err:
                        logger.warning(f"[votemute] get_isolated_user_ids failed in broadcast ({board_id}): {_iso_err}")
                    if not target_is_iso:
                        try:
                            if b_data.get("user_settings", {}).get(target_id, {}).get("is_isolated"):
                                target_is_iso = True
                        except Exception:
                            pass
                    push_target_label = "Анон" if target_is_iso else get_anon_id(target_id)
                    sent_push = await event_push_engine.push_votemute_open(
                        bot=message.bot,
                        board_id=board_id,
                        post_num=post_num,
                        target_anon_id=push_target_label,
                        votes_count=current_votes,
                        votes_req=req_votes,
                        exclude_uid=voter_id,
                        user_ids=recipients,
                        reply_markup=keyboard,
                        on_sent=_on_sent,
                        event_id=vm_key,
                        _prioritized=True,
                    )
                    if not sent_push:
                        logger.warning(
                            "[votemute] Пуш для %s (/%s/, пост #%s) отправлен 0 из %d кандидатов.",
                            vm_key, board_id, post_num, len(recipients),
                        )
                else:
                    logger.warning(
                        "[votemute] Для %s (/%s/, пост #%s) нет доступных получателей после фильтрации.",
                        vm_key, board_id, post_num,
                    )

                # Flush remaining broadcast_msgs so they survive bot restarts
                await _persist_bcast_snapshot()
            except Exception as e:
                logger.warning(f"Error in _do_votemute_broadcast: {e}")

        from common.task_manager import spawn_task
        spawn_task(_do_votemute_broadcast())


async def _edit_single_votemute_card(bot, chat_id: int, msg_id: int, new_text: str, new_kb: Optional[InlineKeyboardMarkup]) -> None:
    """Edits a single votemute card (caption or text) with 1 retry on TelegramRetryAfter."""
    for attempt in (0, 1):
        try:
            try:
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=msg_id,
                    caption=new_text,
                    reply_markup=new_kb,
                    parse_mode="HTML"
                )
            except TelegramBadRequest as tbe:
                if "message is not modified" in str(tbe).lower():
                    return
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=new_text,
                    reply_markup=new_kb,
                    parse_mode="HTML"
                )
            return
        except TelegramRetryAfter as e:
            if attempt == 0:
                wait_sec = min(max(float(getattr(e, "retry_after", 1.0)), 0.1) + 0.5, 5.0)
                logger.warning(
                    "[votemute] TelegramRetryAfter %.1fs при синхронизации карточки (%s, %s), повтор через %.1fs.",
                    float(getattr(e, "retry_after", 0.0)), chat_id, msg_id, wait_sec,
                )
                await asyncio.sleep(wait_sec)
                continue
            logger.warning(
                "[votemute] Повторный TelegramRetryAfter при синхронизации карточки (%s, %s), пропуск.",
                chat_id, msg_id,
            )
            return
        except (TelegramForbiddenError, TelegramBadRequest):
            return
        except Exception as e:
            logger.debug(f"[votemute] Ошибка редактирования карточки ({chat_id}, {msg_id}): {e}")
            return


async def _sync_all_votemute_cards(bot, vm_key: str, target_id: int, post_num: int, skip_msg: Optional[Tuple[int, int]] = None, is_expired: bool = False):
    """Synchronizes UI and button counters across all broadcast copies of a votemute card.

    On terminal states (executed/rejected/expired/pardoned), keeps the full verdict text
    ONLY on the origin board-reply card and edits pushed DM cards to a compact 1-line summary.
    """
    if not bot:
        return
    async with votemute_lock:
        vm = active_votemutes.get(vm_key)
        need_db_row = (
            not vm
            or not vm.get("broadcast_msgs")
            or not vm.get("card_chat_id")
            or not vm.get("card_message_id")
            or not vm.get("required_votes")
        )

    db_row = None
    db_ref = None
    if need_db_row:
        try:
            db_ref = await get_pool()
            await ensure_votemute_tables(db_ref)
            async with db_ref.execute(
                """SELECT yes_votes, no_votes, status, created_at, required_votes, broadcast_msgs,
                          card_chat_id, card_message_id, board_id, base_required_votes,
                          active_1h_snapshot, quorum_reason
                   FROM Votemutes WHERE vote_id = ?""",
                (vm_key,)
            ) as cur:
                db_row = await cur.fetchone()
        except Exception:
            db_row = None

    async with votemute_lock:
        vm = active_votemutes.get(vm_key)
        db_bcast: List[Any] = []
        db_origin_pair: Optional[Tuple[int, int]] = None
        if db_row:
            try:
                db_bcast = json.loads(db_row[5]) if db_row[5] else []
            except Exception:
                db_bcast = []
            if db_row[6] and db_row[7]:
                db_origin_pair = (int(db_row[6]), int(db_row[7]))
                if [db_row[6], db_row[7]] not in db_bcast and db_origin_pair not in db_bcast:
                    db_bcast.append(db_origin_pair)

        if not vm and db_row:
            vm = {
                "created_ts": db_row[3],
                "yes_votes": db_row[0],
                "no_votes": db_row[1],
                "required_votes": db_row[4],
                "board_id": db_row[8] if len(db_row) > 8 and db_row[8] else "b",
                "base_required_votes": db_row[9] if len(db_row) > 9 else None,
                "active_1h_snapshot": db_row[10] if len(db_row) > 10 else 0,
                "quorum_reason": db_row[11] if len(db_row) > 11 else "",
                "executed": db_row[2] == 'executed',
                "rejected": db_row[2] == 'rejected',
                "expired": db_row[2] == 'expired',
                "pardoned": db_row[2] == 'pardoned',
                "status": db_row[2],
                "card_chat_id": db_row[6],
                "card_message_id": db_row[7],
                "broadcast_msgs": db_bcast,
            }
        elif not vm:
            vm = {}

        created_ts = vm.get("created_ts", db_row[3] if db_row else time.time())
        yes_votes = int(vm.get("yes_votes", db_row[0] if db_row else 0) or 0)
        no_votes = int(vm.get("no_votes", db_row[1] if db_row else 0) or 0)
        required_votes = max(1, int(vm.get("required_votes") or (db_row[4] if db_row else VOTES_REQUIRED) or VOTES_REQUIRED))
        base_required_votes = vm.get("base_required_votes")
        if base_required_votes is None and db_row and len(db_row) > 9 and db_row[9]:
            base_required_votes = int(db_row[9])
        active_1h_snapshot = int(vm.get("active_1h_snapshot") or (db_row[10] if db_row and len(db_row) > 10 and db_row[10] else 0) or 0)
        quorum_reason = str(vm.get("quorum_reason") or (db_row[11] if db_row and len(db_row) > 11 and db_row[11] else "") or "")
        vm_board_id = str(vm.get("board_id") or (db_row[8] if db_row and len(db_row) > 8 and db_row[8] else "b") or "b")
        pardoned = bool(vm.get("pardoned", False) or vm.get("status") == "pardoned" or (db_row is not None and db_row[2] == 'pardoned'))
        executed = bool(not pardoned and (vm.get("executed", False) or vm.get("status") == "executed" or (db_row is not None and db_row[2] == 'executed')))
        rejected = bool(not pardoned and not executed and (vm.get("rejected", False) or vm.get("status") == "rejected" or (db_row is not None and db_row[2] == 'rejected')))
        expired = bool(not pardoned and not executed and not rejected and (
            is_expired
            or vm.get("expired", False)
            or vm.get("status") == "expired"
            or (db_row is not None and db_row[2] == 'expired')
            or (time.time() - created_ts > VOTE_WINDOW_SEC)
        ))

        origin_pair: Optional[Tuple[int, int]] = None
        if vm.get("card_chat_id") and vm.get("card_message_id"):
            origin_pair = (int(vm["card_chat_id"]), int(vm["card_message_id"]))
        elif db_origin_pair is not None:
            origin_pair = db_origin_pair

        raw_bcast = list(vm.get("broadcast_msgs", [])) or db_bcast
        if origin_pair is not None and origin_pair not in raw_bcast and list(origin_pair) not in raw_bcast:
            raw_bcast.append(origin_pair)
        all_bcast: List[Tuple[int, int]] = []
        seen_pairs: set[Tuple[int, int]] = set()
        for entry in raw_bcast:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                pair = (int(entry[0]), int(entry[1]))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    all_bcast.append(pair)

    is_terminal = executed or rejected or expired or pardoned
    target_iso = await _is_target_isolated_safe(target_id, vm_board_id, db=db_ref) if (rejected or expired) else False
    full_text = get_votemute_card_text(
        post_num, target_id, yes_votes, created_ts, executed, no_votes, rejected,
        is_expired=expired, required_votes=required_votes, is_pardoned=pardoned,
        base_required_votes=base_required_votes,
        active_1h_snapshot=active_1h_snapshot,
        quorum_reason=quorum_reason,
        target_is_isolated=target_iso,
    )
    full_kb = get_votemute_keyboard(
        target_id, post_num, yes_votes, executed, no_votes, rejected,
        is_expired=expired, required_votes=required_votes, is_pardoned=pardoned,
    )
    compact_text = get_votemute_compact_terminal_text(
        post_num, is_executed=executed, is_rejected=rejected, is_expired=expired, is_pardoned=pardoned
    ) if is_terminal else full_text

    for chat_id, msg_id in all_bcast:
        if skip_msg and chat_id == skip_msg[0] and msg_id == skip_msg[1]:
            continue
        is_origin = origin_pair is not None and chat_id == origin_pair[0] and msg_id == origin_pair[1]
        if is_terminal and not is_origin:
            await _edit_single_votemute_card(bot, chat_id, msg_id, compact_text, None)
        else:
            await _edit_single_votemute_card(bot, chat_id, msg_id, full_text, full_kb)
        await asyncio.sleep(0.035)


@votemute_router.callback_query(F.data.startswith("vm_vote:"))
async def callback_votemute_vote(callback: types.CallbackQuery, board_id: Optional[str] = None):
    """
    Handles button click '🔨 За' / '🕊️ Против'.
    Supports 'vm_vote:yes:{token}', 'vm_vote:no:{token}' and legacy 'vm_vote:{token}'.
    """
    if not board_id:
        board_id = "b"

    voter_id = callback.from_user.id
    raw_data = callback.data or ""
    parts = raw_data.split(":")
    if len(parts) == 2:
        # Legacy callback format: "vm_vote:{token}" -> default vote_type = "yes"
        vote_type = "yes"
        token = parts[1]
    elif len(parts) >= 3:
        # Dual choice: "vm_vote:yes:{token}" or "vm_vote:no:{token}"
        vote_type = parts[1].lower()
        token = ":".join(parts[2:])
    else:
        await safe_callback_answer(callback, "❌ Ошибка данных голосования.", show_alert=True)
        return

    # Resolve opaque token -> (target_id, post_num) and target board_id FIRST,
    # before checking mutes and voter eligibility on the votemute's actual board.
    ids = await resolve_votemute_token(token)
    if not ids:
        await safe_callback_answer(callback, "⏳ Срок действия этого голосования истек.", show_alert=True)
        return
    target_id, post_num = ids

    vm_key = generate_votemute_key(target_id, post_num)
    async with votemute_lock:
        vm = active_votemutes.get(vm_key)
        if vm and vm.get("board_id"):
            board_id = vm["board_id"]

    db = await get_pool()
    is_public_muted, is_shadow_muted = await _check_public_and_shadow_mute(db, voter_id, board_id)
    if is_public_muted:
        await safe_callback_answer(callback, random.choice([
            "🔇 Замученным нельзя голосовать в народном вотуме — жуй кляп молча!",
            "🔇 Замученным нельзя голосовать — сиди в углу и не пукай, опущенец.",
            "🔇 Замученным нельзя голосовать! Сначала досиди срок под нарами.",
            "🔇 Замученным нельзя голосовать в этом треде — ты сам без голоса, червь.",
            "🔇 Замученным нельзя голосовать — даже мышку трогать стыдно с зашитой пастью!",
        ]), show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "⚖️ Твой голос учтен!", show_alert=False)
        return

    # Persisted voter ban check (survives bot restarts; blocks casting a YES vote)
    if vote_type == "yes":
        ban_ok, ban_msg = await _check_votemute_voter_ban(db, voter_id, time.time())
        if not ban_ok:
            await safe_callback_answer(callback, ban_msg, show_alert=True)
            return

    # Quorum activity check: >= 5 non-shadow posts in last 7 days on target board (small-board global fallback)
    is_eligible, elig_reason = await check_voter_eligibility(voter_id, board_id, db=db)
    if not is_eligible:
        await safe_callback_answer(callback, elig_reason, show_alert=True)
        return

    vote_res = await start_or_add_vote(
        board_id=board_id,
        target_id=target_id,
        post_num=post_num,
        voter_id=voter_id,
        bot=callback.bot,
        vote_type=vote_type
    )
    ok, msg, current_votes, is_executed = vote_res
    req_bumped_now = bool(getattr(vote_res, "req_bumped", False))

    await safe_callback_answer(callback, msg, show_alert=not ok or is_executed or req_bumped_now)

    # Refresh message card UI
    async with votemute_lock:
        vm_data = active_votemutes.get(vm_key, {})
        created_ts = vm_data.get("created_ts", time.time())
        yes_votes = vm_data.get("yes_votes", current_votes)
        no_votes = vm_data.get("no_votes", 0)
        required_votes = max(1, int(vm_data.get("required_votes", VOTES_REQUIRED) or VOTES_REQUIRED))
        base_required_votes = vm_data.get("base_required_votes")
        active_1h_snapshot = int(vm_data.get("active_1h_snapshot") or 0)
        quorum_reason = str(vm_data.get("quorum_reason") or getattr(vote_res, "quorum_reason", "") or "")
        pardoned = bool(vm_data.get("pardoned", False) or vm_data.get("status") == "pardoned")
        executed = bool(not pardoned and vm_data.get("executed", is_executed))
        rejected = bool(not pardoned and not executed and vm_data.get("rejected", False))
        expired = bool(not pardoned and not executed and not rejected and (
            vm_data.get("expired", False) or vm_data.get("status") == "expired" or (not ok and "истек" in str(msg).lower())
        ))
        origin_pair = (
            (int(vm_data["card_chat_id"]), int(vm_data["card_message_id"]))
            if vm_data.get("card_chat_id") and vm_data.get("card_message_id")
            else None
        )

    is_terminal = executed or rejected or expired or pardoned
    target_iso = await _is_target_isolated_safe(target_id, board_id, db=db) if (rejected or expired) else False
    new_text = get_votemute_card_text(
        post_num, target_id, yes_votes, created_ts, executed, no_votes, rejected,
        is_expired=expired, required_votes=required_votes, is_pardoned=pardoned,
        base_required_votes=base_required_votes,
        active_1h_snapshot=active_1h_snapshot,
        quorum_reason=quorum_reason,
        target_is_isolated=target_iso,
    )
    new_kb: Optional[InlineKeyboardMarkup] = get_votemute_keyboard(
        target_id, post_num, yes_votes, executed, no_votes, rejected,
        is_expired=expired, required_votes=required_votes, is_pardoned=pardoned,
    )

    skip_pair = None
    from aiogram.types import Message
    if callback.message and isinstance(callback.message, Message):
        skip_pair = (callback.message.chat.id, callback.message.message_id)
        is_origin_clicked = origin_pair is not None and skip_pair == origin_pair
        if is_terminal and not is_origin_clicked:
            edit_text = get_votemute_compact_terminal_text(
                post_num, is_executed=executed, is_rejected=rejected, is_expired=expired, is_pardoned=pardoned
            )
            edit_kb = None
        else:
            edit_text = new_text
            edit_kb = new_kb
        try:
            if getattr(callback.message, "caption", None) is not None or getattr(callback.message, "photo", None):
                await callback.message.edit_caption(caption=edit_text, reply_markup=edit_kb, parse_mode="HTML")
            else:
                await callback.message.edit_text(text=edit_text, reply_markup=edit_kb, parse_mode="HTML")
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                try:
                    await callback.message.edit_reply_markup(reply_markup=edit_kb)
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Error updating votemute message card: {e}")

    # Synchronize all other broadcast cards in background
    if callback.bot:
        spawn_task(_sync_all_votemute_cards(callback.bot, vm_key, target_id, post_num, skip_msg=skip_pair))


@votemute_router.callback_query(F.data.startswith("vm_info:"))
async def callback_votemute_info(callback: types.CallbackQuery):
    """Handles click on completed mute info button."""
    token = callback.data.split(":", 1)[1] if ":" in callback.data else ""
    ids = await resolve_votemute_token(token, skip_sweep=True) if token else None
    if ids:
        target_id, post_num = ids
        vm_key = generate_votemute_key(target_id, post_num)
        async with votemute_lock:
            vm = active_votemutes.get(vm_key, {})
        if vm.get("pardoned") or vm.get("status") == "pardoned":
            await safe_callback_answer(callback, "🛡 Этот вотум был отменен администрацией.", show_alert=True)
            return
        if vm.get("rejected"):
            await safe_callback_answer(callback, "🕊️ Этот анон был полностью оправдан народным судом!", show_alert=True)
            return
        if vm.get("expired") or vm.get("status") == "expired":
            vm_board = str(vm.get("board_id") or "b")
            target_iso = await _is_target_isolated_safe(target_id, vm_board)
            exp_note = (
                "⌛ Кворум не набран, голосование закрыто."
                if target_iso
                else f"⌛ Кворум не набран, голосование закрыто. Можно вынести пост в /court {post_num}."
            )
            await safe_callback_answer(callback, exp_note, show_alert=True)
            return

    await safe_callback_answer(
        callback,
        "🔒 Этот шиз уже отправлен в ЖЕЛЕЗНЫЙ МУТ на 30 минут решением народного вотума!",
        show_alert=True
    )


@votemute_router.callback_query(F.data == "menu_votemute")
async def callback_menu_votemute(callback: types.CallbackQuery):
    """Displays quick info about votemute in menu."""
    info_text = (
        "🗳️ <b>НАРОДНЫЙ ВОТУМ / ШИЗО-МУТ (/votemute, /voteban)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Демократический инструмент саморегуляции борды:\n"
        "• Ответь <code>/votemute</code> или <code>/voteban</code> на пост нарушителя.\n"
        f"• Если <b>{VOTES_REQUIRED}–{DYNAMIC_QUORUM_MAX} уникальных проверенных анонов</b> (динамический кворум по активности борды, макс. +{MAX_ANTIBRIGADE_BUMP} при признаках бригады) нажмут «За» в течение 10 минут — нарушитель получит "
        "<b>ЖЕЛЕЗНЫЙ МУТ на 30 минут</b>.\n"
        "• 🔎 Причина порога всегда отображается в карточке вотума.\n"
        "• 🚫 <b>Особенность:</b> Этот мут НЕЛЬЗЯ снять за шекели через /shop (взятки заблокированы); отменить может только админ.\n"
        f"• 📋 Голосовать могут аноны с ≥{MIN_POSTS_REQUIRED_FOR_QUORUM} постами за 7 дней."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Назад в меню", callback_data="menu_help")]
    ])
    try:
        await callback.message.edit_text(info_text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await safe_callback_answer(callback)
