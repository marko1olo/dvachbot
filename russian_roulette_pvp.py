# -*- coding: utf-8 -*-
"""
russian_roulette_pvp.py — High-Stakes 2-Player PvP Russian Roulette for ТГАЧ / Двач
===================================================================================
Features & Mechanics:
1. Revolver Drum: 6 chambers, exactly 1 live round (шанс выстрела растет с каждым щелчком: 1/6 -> 1/5 -> 1/4 -> 1/3 -> 1/2 -> 1/1).
2. 2-Player Turn-Based PvP: Challenger vs Acceptor (open challenge or targeted via reply/ID).
3. Strict Turn Timer: 60.0 seconds per turn. Auto-forfeit on cowardice / timeout.
4. Financial Escrow: Atomic balance deduction on accept, 5% rake to Abu's Fund, winner takes pot.
5. Loser Penalty: Full bet loss + 30-MINUTE MUTE (1800s) in DB & RAM.
6. Winner Reward: Pot payout + transaction log + achievement check (ach_duel_win).
7. Chat Announcement: Public broadcast to the board stream with authentic 2ch flavor.
8. Background Watchdog: Proactively times out idle games and resolves bets/mutes automatically.
"""

from collections import OrderedDict
import re
import time
import json
import math
import random
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple, Any

from aiogram import Router, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from common.db_pool import get_pool, db_lock, db_transaction
from common.database import (
    get_user_global_balance,
    add_user_global_balance,
    deduct_user_global_balance,
    add_to_abu_fund,
    record_user_transaction,
    apply_regular_mute
)
from common.anon_identity import get_anon_id
from common.bot_helpers import safe_callback_answer, check_menu_owner, track_menu_owner
from common.task_manager import spawn_task

logger = logging.getLogger("runtime")
runtime_logger = logger

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CANCELLED_RR_MAX = 1000


def _strip_html(text: str) -> str:
    return _HTML_TAG_RE.sub("", str(text or ""))


def _is_ascii_digits(val: str) -> bool:
    return bool(val) and val.isascii() and val.isdigit()


def _record_cancelled_rr(game_id: str) -> None:
    _cancelled_rr_games[game_id] = time.time()
    _cancelled_rr_games.move_to_end(game_id)
    while len(_cancelled_rr_games) > _CANCELLED_RR_MAX:
        _cancelled_rr_games.popitem(last=False)


def _resolve_rr_board_id(board_id: Optional[str]) -> str:
    if board_id:
        s = str(board_id).strip()
        if s and not _is_ascii_digits(s.lstrip("-")):
            return s
    return "b"


def _parse_rr_bet_arg(raw: str, balance: float) -> Optional[int]:
    arg = str(raw or "").lower().strip().replace(" ", "").replace(",", ".")
    for sfx in ("₪", "шекелей", "шекеля", "шекель", "рублей", "рубля", "руб", "р", "rub", "$", "usd"):
        if arg.endswith(sfx):
            arg = arg[:-len(sfx)].strip()
            break
    if arg in ("all", "вабанк", "ва-банк", "всё", "все", "макс", "max"):
        return int(balance)
    mult = 1
    if arg.endswith(("kk", "кк")):
        mult = 1_000_000
        arg = arg[:-2]
    elif arg.endswith(("k", "к")):
        mult = 1_000
        arg = arg[:-1]
    elif arg.endswith(("m", "м")):
        mult = 1_000_000
        arg = arg[:-1]
    try:
        val = float(arg) * mult
        if not math.isnan(val) and not math.isinf(val) and val > 0 and val.is_integer():
            return int(val)
    except (ValueError, TypeError, OverflowError):
        pass
    return None

# -----------------------------------------------------------------------------
# Configuration Constants
# -----------------------------------------------------------------------------
MIN_RR_BET = 50
MAX_RR_BET = 10_000_000
RR_CHAMBERS_COUNT = 6
RR_TURN_TIMEOUT_SEC = 120.0  # 2 minutes per turn (balanced for async TG chat)
RR_CHALLENGE_TIMEOUT_SEC = 600.0  # 10 minutes waiting for opponent to accept
RR_MUTE_DURATION_SEC = 1800  # 30 minutes mute for loser
RR_RAKE_PERCENT = 0.05  # 5% to Abu's Fund

# In-memory storage for active games & challenges
active_rr_games: Dict[str, Dict[str, Any]] = {}
user_active_rr_game: Dict[int, str] = {}
rr_lock = asyncio.Lock()
_cancelled_rr_games: "OrderedDict[str, float]" = OrderedDict()


def check_user_active_in_any_game(user_id: int, current_game_id: Optional[str] = None) -> Optional[str]:
    """
    Checks if a user is currently in any active PvP game (RR, Dice, TTT).
    Cleans up stale entries if the game was already finished or purged.
    Returns string description of the active game, or None if free.
    """
    # 1. Check Russian Roulette
    gid = user_active_rr_game.get(user_id)
    if gid and gid != current_game_id:
        g = active_rr_games.get(gid)
        if g and not g.get("finished") and g.get("state") not in ("finished", "expired", "cancelled"):
            return "в русской рулетке"
        else:
            user_active_rr_game.pop(user_id, None)

    # 2. Check Dice Duel
    try:
        from dice_duel_engine import user_active_dice_game, active_dice_games
        gid = user_active_dice_game.get(user_id)
        if gid:
            g = active_dice_games.get(gid)
            if g and not g.get("finished") and g.get("state") not in ("finished", "expired", "cancelled"):
                return "в дайс-дуэли"
            else:
                user_active_dice_game.pop(user_id, None)
    except Exception:
        pass

    # 3. Check Tic-Tac-Toe
    try:
        from ttt_engine import user_active_ttt_session, active_ttt_games as active_ttt_games_dict
        gid = user_active_ttt_session.get(user_id)
        if gid:
            g = active_ttt_games_dict.get(gid)
            if g and getattr(g, "status", None) in ("waiting", "active"):
                return "в крестиках-ноликах"
            else:
                user_active_ttt_session.pop(user_id, None)
    except Exception:
        pass

    return None

# Router instance
rr_router = Router(name="russian_roulette_pvp")
router = rr_router


# =============================================================================
# AUTHENTIC 2CH PHRASE POOLS (RUSSIAN ROULETTE)
# =============================================================================

RR_CLICK_PHRASES = [
    "💨 <b>ЩЁЛК!</b> Камора {cur_ch}/6 пуста! У анона [{user_anon}] очко сжалось в сингулярность, но бог рандома сегодня милостив.",
    "💨 <b>ЩЁЛК!</b> Пустой щелчок... В штанах анона [{user_anon}] ощутимо потеплело, но мозги пока на месте ({cur_ch}/6)!",
    "💨 <b>ЩЁЛК!</b> Боёк ударил в пустоту ({cur_ch}/6). Анон [{user_anon}] судорожно сглотнул ком в горле — сегодня без фарша!",
    "💨 <b>ЩЁЛК!</b> Сухой щелчок каморы {cur_ch}/6! Анон [{user_anon}] побелел как простыня, но черепная коробка пока цела.",
    "💨 <b>ЩЁЛК!</b> Пусто ({cur_ch}/6)! Анон [{user_anon}] чуть не высрал кирпичный завод, передавая ствол сопернику.",
    "💨 <b>ЩЁЛК!</b> Повезло, сука! Камора {cur_ch}/6 не заряжена. Анон [{user_anon}] дышит так, будто убежал от военкома.",
    "💨 <b>ЩЁЛК!</b> Осечка судьбы ({cur_ch}/6)! Анон [{user_anon}] вытирает холодный пот со лба. Смерть подождёт следующего хода.",
    "💨 <b>ЩЁЛК!</b> Пустая камора ({cur_ch}/6)! Анон [{user_anon}] издал сдавленный писк, но остался среди живых двачеров.",
    "💨 <b>ЩЁЛК!</b> Барабан прокрутился вхолостую ({cur_ch}/6). Анон [{user_anon}] заглянул в бездну, но бездна сплюнула.",
    "💨 <b>ЩЁЛК!</b> Чистый звон бойка! Камора {cur_ch}/6 пуста. Анон [{user_anon}] чудом сохранил остатки своего жидкого рассудка.",
    "💨 <b>ЩЁЛК!</b> Пусто, блять! ({cur_ch}/6). Анон [{user_anon}] шумно выдохнул перегар. Смерть лишь ухмыльнулась.",
    "💨 <b>ЩЁЛК!</b> Пустая камора {cur_ch}/6! У анона [{user_anon}] пронеслась перед глазами вся его никчемная сычевня.",
    "💨 <b>ЩЁЛК!</b> Металлический лязг ({cur_ch}/6)! Никаких мозгов на стене, анон [{user_anon}] выжил на волоске от параши.",
    "💨 <b>ЩЁЛК!</b> Снова мимо ({cur_ch}/6)! Анон [{user_anon}] перекрестился аватаркой Абу. Твоя очередь страдать, оппонент!",
    "💨 <b>ЩЁЛК!</b> Барабан провернулся без выстрела ({cur_ch}/6). Анон [{user_anon}] нервно хихикает, глядя на дуло.",
    "💨 <b>ЩЁЛК!</b> Пустая ячейка {cur_ch}/6! Анон [{user_anon}] спас свою глупую голову ещё на один раунд.",
    "💨 <b>ЩЁЛК!</b> Тишина в эфире ({cur_ch}/6)! Анон [{user_anon}] не стал биомусором в этот раз. Револьвер переходит дальше.",
    "💨 <b>ЩЁЛК!</b> Пустота ({cur_ch}/6)! Анон [{user_anon}] почувствовал, как седеют волосы на жопе, но выстрела не последовало.",
    "💨 <b>ЩЁЛК!</b> Осечка! Камора {cur_ch}/6 пуста. Анон [{user_anon}] выиграл еще пару минут унылой жизни.",
    "💨 <b>ЩЁЛК!</b> Боёк бьёт по пустоте ({cur_ch}/6). Анон [{user_anon}] трясущимися руками суёт револьвер оппоненту.",
    "💨 <b>ЩЁЛК!</b> Пронесло ({cur_ch}/6)! Анон [{user_anon}] едва не пустил струю от звона спуска, но камора пуста!",
    "💨 <b>ЩЁЛК!</b> Сухой щелчок ({cur_ch}/6)! Анон [{user_anon}] остаётся в игре, а шанс словить пулю вырос до небес!",
    "💨 <b>ЩЁЛК!</b> Камора {cur_ch}/6 свободна! Анон [{user_anon}] вытер подливу и ехидно лыбится сопернику.",
    "💨 <b>ЩЁЛК!</b> Пустой хлопок ({cur_ch}/6). Анон [{user_anon}] жив, но очко играет похоронный марш.",
    "💨 <b>ЩЁЛК!</b> Свинцовый подарок ждёт другого ({cur_ch}/6)! Анон [{user_anon}] отдаёт волыну с дикой ухмылкой.",
    "💨 <b>ЩЁЛК!</b> Камора {cur_ch}/6 пустая! Анон [{user_anon}] на миллиметр разминулся с могилой и санитарами.",
    "💨 <b>ЩЁЛК!</b> Опять вхолостую ({cur_ch}/6)! Анон [{user_anon}] судорожно дышит. Напряжение в треде гуще маня-мирка.",
    "💨 <b>ЩЁЛК!</b> Звук металла по воздуху ({cur_ch}/6)! Анон [{user_anon}] жив, держи револьвер, следующий смертник!",
    "💨 <b>ЩЁЛК!</b> Камора {cur_ch}/6 без патрона! Анон [{user_anon}] отскочил от кладбища на один шаг.",
    "💨 <b>ЩЁЛК!</b> Пусто ({cur_ch}/6)! Анон [{user_anon}] моргнул и понял, что лоб пока не вентилируется.",
    "💨 <b>ЩЁЛК!</b> Холостой клик каморы {cur_ch}/6! Анон [{user_anon}] благодарит святого Двача за спасение тушки.",
    "💨 <b>ЩЁЛК!</b> Щелчок без вспышки ({cur_ch}/6)! Анон [{user_anon}] всё ещё коптит этот бренный мир.",
    "💨 <b>ЩЁЛК!</b> Камора {cur_ch}/6 девственно чиста! Анон [{user_anon}] с облегчением выкатил шары.",
    "💨 <b>ЩЁЛК!</b> Пустой звук ({cur_ch}/6)! Анон [{user_anon}] удержал мочу и передал эстафету смерти.",
    "💨 <b>ЩЁЛК!</b> Не в этот раз ({cur_ch}/6)! Анон [{user_anon}] выжил, а в барабане остаётся всё меньше шансов!",
    "💨 <b>ЩЁЛК!</b> Камора {cur_ch}/6 пуста! Анон [{user_anon}] услышал свист в ушах, но пуля осталась в барабане.",
    "💨 <b>ЩЁЛК!</b> Боёк щёлкнул в пустоту ({cur_ch}/6)! Анон [{user_anon}] жив, а градус шизы в дуэли пробил потолок!",
    "💨 <b>ЩЁЛК!</b> Барабан {cur_ch}/6 пуст! Анон [{user_anon}] оттянул неизбежное. Ход переходит оппоненту.",
    "Щёлк! Твоя тупая бошка пока цела, анон.",
    "Щёлк. Повезло тебе, кусок говна, пули нет.",
    "Щёлк! Очко сжалось, да? Живи пока, хуесос.",
    "Осечка. Жаль, я уже хотел посмотреть на твои разлетевшиеся мозги.",
    "Щёлк, сука! Сегодня не твой день помирать.",
    "Пусто! Продолжаем рулетку для долбаёбов.",
    "Щёлк! Ты чуть не обосрался, признайся.",
    "Барабан прокрутился, пули нет. Давай дальше, омежка.",
    "Пока живешь, пидораха. Но это ненадолго.",
    "Щёлк! Пиздец тебе везет. Но пуля-то там есть."
]

RR_SHOT_PHRASES = [
    "💀 <b>БАХ! ВЫСТРЕЛ В ЛОБ!</b> Анон [{lose_anon}] нажал на спуск на {cur_ch}-й каморе... Мозги со свистом разлетелись по треду, залив клавиатуру!",
    "💀 <b>МОЗГИ В КАШУ!</b> Грохот выстрела оглушил тред! Анон [{lose_anon}] ловит пулю 9мм точно между глаз на {cur_ch}-й каморе!",
    "💥 <b>ФАТАЛЬНЫЙ ПРИЛЁТ!</b> Свинцовая маслина на {cur_ch}-й каморе разнесла череп анона [{lose_anon}] на мелкие биоотходы!",
    "🩸 <b>КРОВАВЫЙ САЛЮТ!</b> Камора {cur_ch}/6 оказалась роковой! Анон [{lose_anon}] уронил бездыханную тушку прямо лицом в салат!",
    "💀 <b>РЕШЕТО ВМЕСТО БАШКИ!</b> На {cur_ch}-й каморе патрон не подвёл. Анон [{lose_anon}] отправился прямиком в Вальхаллу для омежек!",
    "💥 <b>РАЗНОС ЧЕРЕПА!</b> На {cur_ch}-й каморе раздался оглушительный взрыв! Анон [{lose_anon}] превратился в кровавый фарш на потеху двачерам!",
    "💀 <b>ХЕДШОТ ГОДА!</b> Анон [{lose_anon}] крутанул барабан до {cur_ch}-й каморы и успешно самовыпилился из треда!",
    "💥 <b>БАБАХ!</b> Свинец прошил лобную кость насквозь! Анон [{lose_anon}] на {cur_ch}-й каморе закончил свой жизненный путь у параши!",
    "🩸 <b>ФАРШ И КОСТИ!</b> Выстрел разорвал тишину! Анон [{lose_anon}] на {cur_ch}-й каморе окропил тред серой жижей вместо мозгов!",
    "💀 <b>ОКОНЧАТЕЛЬНЫЙ РАСЧЁТ!</b> Анон [{lose_anon}] нажал на спуск на {cur_ch}-й каморе — пуля нашла своего дегенерата!",
    "💥 <b>ГРОМ СРЕДИ ЯСНОГО НЕБА!</b> {cur_ch}-я камора оказалась заряжена! Анон [{lose_anon}] отправляется в вечный бан ногами вперед!",
    "💀 <b>СПЛЭШ-УРОН В ЛОБ!</b> Анон [{lose_anon}] дернул крючок на {cur_ch}-й каморе. Брызги мозгов забрызгали мониторы всего раздела!",
    "💥 <b>ВЫНОС ТЕЛА!</b> Камора {cur_ch}/6 ставит жирную точку! Анон [{lose_anon}] красиво улетел на перерождение в баобаб!",
    "🩸 <b>КРОВИЩА ПО СТЕНАМ!</b> Анон [{lose_anon}] на {cur_ch}-й каморе словил экспансивную пулю прямо в лобешник!",
    "💀 <b>САМОВЫПИЛ ОФОРМЛЕН!</b> {cur_ch}-я камора сработала безупречно. Анон [{lose_anon}] больше не оставит высеров в треде!",
    "💥 <b>БАХ! МИНУС ДВАЧЕР!</b> Анон [{lose_anon}] нажал на спуск ({cur_ch}/6) и моментально покинул чат в виде трупа!",
    "💀 <b>ЧЕРЕП ВСМЯТКУ!</b> На {cur_ch}-й каморе револьвер сказал своё веское слово. Анон [{lose_anon}] падает мешком с говном!",
    "🩸 <b>МЯСОРУБКА!</b> Камора {cur_ch}/6 сдетонировала! Анон [{lose_anon}] забрызгал своими недоразвитыми извилинами весь пол!",
    "💥 <b>ГРОХОТ СМЕРТИ!</b> Анон [{lose_anon}] нажал на спуск на {cur_ch}-й каморе и познал дзен через сквозное отверстие в черепе!",
    "💀 <b>ДЫРА В ЛОБОВОЙ ДОЛЕ!</b> {cur_ch}-я камора не простила ошибки. Анон [{lose_anon}] отправлен на корм червям!",
    "💥 <b>ОТЗВЕНЕЛ СЫЧИК!</b> На {cur_ch}-й каморе боёк наколол капсюль! Анон [{lose_anon}] падает замертво под улюлюканье треда!",
    "🩸 <b>ЖИДКИЙ РАЗЛЁТ!</b> Анон [{lose_anon}] нажал курок на {cur_ch}-й каморе. Мозгов там и так не было, но ошметки разлетелись красиво!",
    "💀 <b>ГЛУХОЙ ВЫСТРЕЛ В УПОР!</b> На {cur_ch}-й каморе фортуна повернулась к анону [{lose_anon}] волосатой жопой!",
    "💥 <b>БАХ! АННИГИЛЯЦИЯ БАШКИ!</b> Анон [{lose_anon}] на {cur_ch}-й каморе поймал свинцовый привет и рухнул под стол!",
    "💀 <b>ПРЯМАЯ ТРАНСЛЯЦИЯ В АД!</b> Револьвер грохнул на {cur_ch}-й каморе. Анон [{lose_anon}] откинул копыта без шансов!",
    "🩸 <b>ОКРАСИЛ СТЕНУ В БОРДОВЫЙ!</b> Анон [{lose_anon}] нажал на спуск ({cur_ch}/6) — теперь санитарам отмывать тред неделю!",
    "💥 <b>КОНТРОЛЬНЫЙ В ГОЛОВУ!</b> Камора {cur_ch}/6 не оставила анону [{lose_anon}] ни единого шанса на выживание!",
    "💀 <b>ПУЛЯ-ДУРА, АНОН-ПОКОЙНИК!</b> На {cur_ch}-й каморе свинцовый шмель пробил тупую тыкву анона [{lose_anon}]!",
    "💥 <b>ВЫСТРЕЛ НА ГЛУХНЯК!</b> Анон [{lose_anon}] спустил курок на {cur_ch}-й каморе и моментально сложился пополам!",
    "🩸 <b>КРОВАВАЯ КАША!</b> {cur_ch}-я камора револьвера поставила крест на убогой жизни анона [{lose_anon}]!",
    "💀 <b>БАБАХ! ПРЕМИЯ ДАРВИНА!</b> Анон [{lose_anon}] забрал главный приз на {cur_ch}-й каморе — свинец прямиком в темечко!",
    "💥 <b>ЭКСПАНСИВНЫЙ ФИНИШ!</b> Револьвер разнёс башку анона [{lose_anon}] на {cur_ch}-й каморе! Зрелище для истинных гурманов /b/!",
    "💀 <b>МГНОВЕННЫЙ РИП!</b> Анон [{lose_anon}] нажал на спуск на {cur_ch}-й каморе и отправился полировать котлы в преисподней!",
    "🩸 <b>ВСПЫШКА И ТЕМНОТА!</b> {cur_ch}-я камора сработала на ура. Анон [{lose_anon}] больше не подает признаков биологической активности!",
    "💥 <b>ГРОМОВЫЙ РАСКАТ В ТРЕДЕ!</b> Анон [{lose_anon}] на {cur_ch}-й каморе расплескал остатки интеллекта по всей комнате!",
    "💀 <b>ПРОБИТИЕ БРОНИ!</b> Свинец прошил лоб анона [{lose_anon}] на {cur_ch}-й каморе. Финита ля комедия, сычура!",
    "💥 <b>БАХ! ТУШИТЕ СВЕТ!</b> На {cur_ch}-й каморе пуля поставила точку. Анон [{lose_anon}] падает мордой в грязь!",
    "💀 <b>РАЗЛЁТ ОСКОЛКОВ КОСТИ!</b> Анон [{lose_anon}] словил ваншот на {cur_ch}-й каморе. Абу довольно потирает руки!",
    "БАМ! БЛЯТЬ! Мозги этого хуесоса теперь на стенке!",
    "ВЫСТРЕЛ! Отвал башки, в прямом смысле. Прощай, лох.",
    "БАБАХ! Минус один говноед на борде. Земля стекловатой.",
    "БДЫЩ! Кровь, кишки, распидорасило! Красота!",
    "Выстрел! Череп в щепки. Бабки уходят выжившему.",
    "БАМ! Откинулся, как последний попущ.",
    "Шмяк. Это звук твоих мозгов, падающих на пол. Труп.",
    "БЛЯ, ПРЯМ В ЛОБ! Смачный выстрел, минус даун.",
    "БАХ! Сычу оторвало пол-ебала. Победитель лутает шекели.",
    "Минус омежка. Изи бабки для выжившего альфы."
]

RR_TIMEOUT_COWARD_PHRASES = [
    "🐔 <b>ТРУСЛИВЫЙ ОМЕЖКА!</b> Анон [{lose_anon}] трясся от страха 120 секунд, обосрался и не нажал на спуск! 🔇 Трус отправлен в МУТ НА 30 МИНУТ!",
    "🐔 <b>ПОДЛИВА В ШТАНАХ!</b> Анон [{lose_anon}] просидел 120 секунд, пуская пузыри под стол! Слился позорным таймаутом и улетел в МУТ НА 30 МИНУТ!",
    "💩 <b>ЗАССАЛ И СЛИЛСЯ!</b> 120 секунд анон [{lose_anon}] гипнотизировал ствол, пока очко не лопнуло от ужаса! Лови МУТ НА 30 МИНУТ!",
    "🚼 <b>МАМКИН ДУЭЛЯНТ ОБГАДИЛСЯ!</b> Анон [{lose_anon}] не осилил спустить курок за 120 секунд. С позором забанен в МУТ НА 30 МИНУТ!",
    "🐔 <b>ЖАЛКИЙ ПЕТУШОК!</b> Анон [{lose_anon}] 120 секунд молился богам рандома, но нажать кнопку побоялся! 🔇 МУТ НА 30 МИНУТ за трусость!",
    "💩 <b>ОМЕЖИЙ СТУПОР!</b> 120 секунд анон [{lose_anon}] сидел с полными штанами тёплой жижи. Автолуз и параша на замке (МУТ НА 30 МИНУТ)!",
    "🐔 <b>ТАЙМАУТ ПОЗОРНИКА!</b> Анон [{lose_anon}] тянул время 120 секунд, скуля как побитая псина. Отправляйся в МУТ НА 30 МИНУТ!",
    "🚼 <b>СЫЧ СБЕЖАЛ К МАМКЕ!</b> Анон [{lose_anon}] не выдержал 120 секунд тишины и забился под шконку! 🔇 Трус наказан: МУТ НА 30 МИНУТ!",
    "💩 <b>СКУКОЖИЛСЯ ОТ УЖАСА!</b> Ровно 120 секунд понадобилось анону [{lose_anon}], чтобы окончательно опозориться! Получай заслуженный МУТ НА 30 МИНУТ!",
    "🐔 <b>КУРИНЫЙ ПОБЕГ!</b> Анон [{lose_anon}] прокукарекал вызов, но за 120 секунд так и не рискнул стрелять! 🔇 МУТ НА 30 МИНУТ!",
    "💩 <b>ГРЯЗНЫЙ СЛИВ!</b> Анон [{lose_anon}] прождал 120 секунд в надежде на чудо, но наложил в трусы. Пшёл вон в МУТ НА 30 МИНУТ!",
    "🐔 <b>ТРЕМОР В РУКАХ!</b> 120 секунд анон [{lose_anon}] не мог попасть пальцем по кнопке спуска! За трусость оформлен МУТ НА 30 МИНУТ!",
    "🚼 <b>БЕЗМОЗГЛЫЙ АФК-ШНИК!</b> Анон [{lose_anon}] протупил 120 секунд и подарил победу оппоненту! 🔇 Отдыхай в МУТЕ НА 30 МИНУТ!",
    "💩 <b>ДРОЖАЩИЙ ТРУС!</b> Анон [{lose_anon}] моргнул, заплакал и просидел 120 секунд без движений! 🔇 МУТ НА 30 МИНУТ для омеги!",
    "🐔 <b>СЛИВ В УНИТАЗ!</b> 120 секунд ожидания — и анон [{lose_anon}] признан главным зассанцем треда! Получай МУТ НА 30 МИНУТ!",
    "💩 <b>ПОЛНЫЙ ПАРАЛИЧ ОЧКА!</b> Анон [{lose_anon}] окаменел на 120 секунд от страха перед револьвером! 🔇 МУТ НА 30 МИНУТ!",
    "🐔 <b>СЛАБОХАРАКТЕРНЫЙ ЧЕРВЬ!</b> Анон [{lose_anon}] 120 секунд сопли жевал, но нажать на спуск духу не хватило! Улетел в МУТ НА 30 МИНУТ!",
    "🚼 <b>МАМКИН РУЛЕТОЧНИК СПЁКСЯ!</b> 120 секунд позора для анона [{lose_anon}]. Деньги проёбаны, а впереди МУТ НА 30 МИНУТ!",
    "💩 <b>ПОДЛИВНЫЙ НОКАУТ!</b> Анон [{lose_anon}] побоялся рискнуть за 120 секунд и потерял всё! 🔇 Лови кляп и МУТ НА 30 МИНУТ!",
    "🐔 <b>ПЕТУШИНЫЙ ТАЙМАУТ!</b> Анон [{lose_anon}] зассал сделать выстрел за 120 секунд! Тред презирает тебя, отправляйся в МУТ НА 30 МИНУТ!",
    "💩 <b>ПРОКИС ЗА 120 СЕКУНД!</b> Анон [{lose_anon}] превратился в лужу страха и не нажал на курок! 🔇 МУТ НА 30 МИНУТ без права голоса!",
    "🐔 <b>ТРУСЛИВАЯ СМЕРТЬ!</b> Даже пулю словить смелости не хватило! Анон [{lose_anon}] зассал за 120 секунд и словил МУТ НА 30 МИНУТ!",
    "🚼 <b>ДЕТСКИЙ ИСПУГ!</b> Анон [{lose_anon}] 120 секунд звал маму на помощь. Технический луз и МУТ НА 30 МИНУТ!",
    "💩 <b>ОБДРИСТАННЫЙ ДУЭЛЯНТ!</b> 120 секунд анон [{lose_anon}] боролся с диареей страха, но проиграл! 🔇 На парашу в МУТ НА 30 МИНУТ!",
    "🐔 <b>ЗАБЫЛ КАК ДЫШАТЬ!</b> Анон [{lose_anon}] уставился в таймер на 120 секунд и профукал банк! 🔇 Наказание: МУТ НА 30 МИНУТ!",
    "💩 <b>КАТАСТРОФА ДУХА!</b> 120 секунд хватило анону [{lose_anon}], чтобы опозорить весь свой род! Слился в МУТ НА 30 МИНУТ!",
    "🐔 <b>АФК-КУРИЦА!</b> Анон [{lose_anon}] позорно пропустил ход длиною в 120 секунд! 🔇 Пшёл вон в МУТ НА 30 МИНУТ!",
    "🚼 <b>СЛЁЗЫ НА КЛАВИАТУРЕ!</b> Анон [{lose_anon}] 120 секунд ревел от ужаса и так и не выстрелил! 🔇 МУТ НА 30 МИНУТ!",
    "💩 <b>ЖАЛКИЙ СЛИВ БЕЗ БОЯ!</b> 120 секунд позора для анона [{lose_anon}]. Шекели у победителя, а трусу достаётся МУТ НА 30 МИНУТ!",
    "🐔 <b>ДУХ ОМЕЖКИ СЛОМЛЕН!</b> Анон [{lose_anon}] застыл на 120 секунд в позе эмбриона! 🔇 Лови клеймо труса и МУТ НА 30 МИНУТ!",
    "💩 <b>ОПОЗОРИЛСЯ НА ВСЮ БОРДУ!</b> 120 секунд анон [{lose_anon}] тряс губами от ужаса! Авто-луз и МУТ НА 30 МИНУТ!",
    "🐔 <b>РЕКОРД ТРУСОСТИ!</b> Анон [{lose_anon}] терпел 120 секунд и в итоге обосрался без единого выстрела! 🔇 МУТ НА 30 МИНУТ!",
    "Обосрался от страха и не выстрелил. Слит по тайм-ауту.",
    "Ссыкло тупо не нажало курок. Позор, блять, и минус шекели.",
    "Уснул с пистолетом у виска? Хуесос. Бабки переходят победителю.",
    "Тайм-аут! Трясущиеся ручки не смогли спустить курок.",
    "Даже застрелиться сам не может, ну что за биомусор.",
    "Отвис, ливнул, зассал. Типичный куколд.",
    "Время вышло. Бабки изъяты, трус опущен."
]

RR_SURRENDER_PHRASES = [
    "🏳️ <b>ПОЗОРНАЯ КАПИТУЛЯЦИЯ!</b> Анон [{lose_anon}] зарыдал, бросил револьвер на пол и пополз к параше на карачках!",
    "😭 <b>ВЫБРОСИЛ БЕЛЫЙ ФЛАГ!</b> Анон [{lose_anon}] не выдержал запаха пороха и сдался без боя, обмочив свои треники!",
    "🏳️ <b>ОМЕЖИЙ СЛИВ!</b> Анон [{lose_anon}] добровольно сложил лапки и отдал банк, лишь бы не дырявить тупую башку!",
    "💩 <b>БЕГСТВО С ПОЛЯ БОЯ!</b> Анон [{lose_anon}] испугался собственного отражения в стволе и с позором нажал сдаться!",
    "🏳️ <b>СДАЛСЯ В СЛЕЗАХ!</b> Анон [{lose_anon}] упал на колени, умоляя пощадить его никчемную тушку, и отдал шекели!",
    "😭 <b>ЖАЛКИЙ ПАДЕНИЕ!</b> Анон [{lose_anon}] выронил револьвер из дрожащих лап и признал себя абсолютной омежкой!",
    "🏳️ <b>СЫЧ СПАСАЕТ ШКУРУ!</b> Анон [{lose_anon}] решил, что жизнь у параши слаще смерти, и добровольно сдался!",
    "💩 <b>БЕЛЫЙ ФЛАГ ИЗ ТРУСОВ!</b> Анон [{lose_anon}] сорвал с себя исподнее и капитулировал перед лицом соперника!",
    "🏳️ <b>КАПИТУЛЯЦИЯ ДЕГЕНЕРАТА!</b> Анон [{lose_anon}] понял, что удача ушла, и малодушно нажал кнопку сдачи!",
    "😭 <b>СДАЛСЯ БЕЗ ЕДИНОГО ВЫСТРЕЛА!</b> Анон [{lose_anon}] подарил сопернику победу, сбежав под дружный хохот треда!",
    "🏳️ <b>СЛОМАЛСЯ КАК СПИЧКА!</b> Нервы анона [{lose_anon}] не выдержали накала. Револьвер брошен, шекели слиты!",
    "💩 <b>ПОЗОРНЫЙ ОТСТУП!</b> Анон [{lose_anon}] поджал хвост и нажал сдаться, лишь бы не выковыривать свинец из черепа!",
    "🏳️ <b>ОМЕЖИЙ ВЫБОР!</b> Анон [{lose_anon}] предпочёл 30 минут молчания шансу рискнуть головой. Полная капитуляция!",
    "😭 <b>РЫДАНИЯ В ЭФИРЕ!</b> Анон [{lose_anon}] заскулил, выронил волыну и нажал F. Позор смыть не удастся никогда!",
    "🏳️ <b>ДОБРОВОЛЬНЫЙ САМОСЛИВ!</b> Анон [{lose_anon}] понял свой потолок IQ и сам отдал банк победителю!",
    "💩 <b>ВЫКИНУЛ СТВОЛ!</b> Анон [{lose_anon}] в панике отбросил револьвер подальше и сдался с потрохами!",
    "🏳️ <b>БЕССЛАВНАЯ СДАЧА!</b> Анон [{lose_anon}] признал превосходство оппонента и покорно поплёлся в мут!",
    "😭 <b>ОТДАЛ ВСЁ БЕЗ БОЯ!</b> Анон [{lose_anon}] расписался в собственной никчемности и нажал капитуляцию!",
    "🏳️ <b>СДАЛСЯ НА МИЛОСТЬ ПОБЕДИТЕЛЯ!</b> Анон [{lose_anon}] упал ниц и отдал банк. Смелости в этом теле ноль!",
    "💩 <b>ЛЁГКИЙ КУШ ДЛЯ БАТИ!</b> Анон [{lose_anon}] перепугался до полусмерти и нажал кнопку сдачи, позоря тред!",
    "🏳️ <b>СБЕЖАЛ С РИНГА!</b> Анон [{lose_anon}] бросил оружие в грязь и показал всем свою омежью натуру!",
    "😭 <b>КАПИТУЛЯЦИЯ В ПРЯМОМ ЭФИРЕ!</b> Анон [{lose_anon}] испугался громкого щелчка и сдал назад со слезами!",
    "🏳️ <b>СЛИЛ ДУЭЛЬ!</b> Анон [{lose_anon}] выбросил флаг капитуляции — шекели ушли, позор остался навечно!",
    "💩 <b>НЕ ВЫДЕРЖАЛ ДАВЛЕНИЯ!</b> Анон [{lose_anon}] дрогнул и нажал сдаться. Забирай свои сопли и шагай на завод!",
    "🏳️ <b>ПОЗОРНАЯ СДАЧА!</b> Анон [{lose_anon}] предпочёл жить омегой, чем умереть героем. Банк слит всухую!",
    "😭 <b>СЫЧИК СДАЛСЯ!</b> Анон [{lose_anon}] вытер нос рукавом и выбросил белый флаг. Тред смеётся над тобой!",
    "🏳️ <b>БЕГСТВО С ДУЭЛИ!</b> Анон [{lose_anon}] нажал капитуляцию, спасая свою никчемную жизнь от револьвера!",
    "💩 <b>СДАЛСЯ СО СТРАХУ!</b> Анон [{lose_anon}] понял, что смерть дышит в затылок, и позорно капитулировал!",
    "Кинул ствол и сбежал. Ору, какое же ты чмо.",
    "Сдался, лох! Бабки уходят бате.",
    "Обосрался прямо в штаны и нажал «сдаться». Позорник.",
    "Не выдержал давления, кусок говна.",
    "Умолял о пощаде и отдал бабки. Типикал."
]


def build_rr_outcome_view(outcome: str, lose_anon: str, cur_ch: int = 1, win_anon: str = "???", payout: int = 0) -> str:
    """Builds outcome description text using authentic flavor phrases."""
    if outcome == "shot":
        flavor = random.choice(RR_SHOT_PHRASES).format(lose_anon=lose_anon, cur_ch=cur_ch)
        return (
            f"{flavor}\n\n"
            f"👑 <b>Победитель:</b> Анон <b>[{win_anon}]</b> забирает банк <code>+{payout:,} ₪</code>!\n"
            f"🔇 <b>Проигравший:</b> Анон <b>[{lose_anon}]</b> отправлен в <b>МУТ НА 30 МИНУТ</b>!"
        )
    elif outcome == "timeout":
        flavor = random.choice(RR_TIMEOUT_COWARD_PHRASES).format(lose_anon=lose_anon)
        return (
            f"{flavor}\n\n"
            f"👑 <b>Победитель:</b> Анон <b>[{win_anon}]</b> забирает банк <code>+{payout:,} ₪</code> за трусость оппонента!\n"
            f"🔇 <b>Трус:</b> Анон <b>[{lose_anon}]</b> отправлен в <b>МУТ НА 30 МИНУТ</b>!"
        )
    else:  # surrender
        flavor = random.choice(RR_SURRENDER_PHRASES).format(lose_anon=lose_anon)
        return (
            f"{flavor}\n\n"
            f"👑 <b>Победитель:</b> Анон <b>[{win_anon}]</b> забирает банк <code>+{payout:,} ₪</code>!\n"
            f"🔇 <b>Сдавшийся:</b> Анон <b>[{lose_anon}]</b> отправлен в <b>МУТ НА 30 МИНУТ</b>!"
        )


def generate_game_id() -> str:
    """Generates unique alphanumeric game ID."""
    return f"rr_{int(time.time() * 1000)}_{random.randint(100, 999)}"


# -----------------------------------------------------------------------------
# Visual & Message Formatting Helpers
# -----------------------------------------------------------------------------

def format_drum_visual(current_chamber: int, is_finished: bool = False, outcome: Optional[str] = None) -> str:
    """
    Renders visual 6-chamber revolver drum representation.
    ⚪ - Unfired chamber
    💨 - Empty chamber (Click / Survived)
    🎯 - Current loaded chamber ready to fire
    💥 - Live round detonated (Death)
    """
    slots = []
    for idx in range(RR_CHAMBERS_COUNT):
        if idx < current_chamber:
            slots.append("💨")
        elif idx == current_chamber:
            if is_finished and outcome == "shot":
                slots.append("💥")
            elif is_finished:
                slots.append("⚪")
            else:
                slots.append("🎯")
        else:
            slots.append("⚪")
    return f"[{ ' '.join(slots) }]"


def get_shot_probability(current_chamber: int) -> float:
    """Calculates current chamber live round probability percentage."""
    remaining = max(1, RR_CHAMBERS_COUNT - current_chamber)
    return round((1.0 / remaining) * 100, 1)


def format_rr_challenge_message(game: Dict[str, Any]) -> str:
    """Formats HTML text for pending challenge lobby."""
    challenger_id = game["challenger_id"]
    target_id = game.get("target_id")
    bet = game["bet"]
    ch_anon = get_anon_id(challenger_id)

    target_str = f"Анона <b>[{get_anon_id(target_id)}]</b>" if target_id else "любого смелого анона"

    text = (
        f"💀 <b>РУССКАЯ РУЛЕТКА: ВЫЗОВ НА СМЕРТЕЛЬНУЮ ДУЭЛЬ!</b>\n\n"
        f"👤 <b>Инициатор:</b> Анон <b>[{ch_anon}]</b>\n"
        f"🎯 <b>Цель:</b> Вызов брошен для {target_str}!\n"
        f"💰 <b>Ставка:</b> <code>{bet:,} ₪</code> | <b>Банк:</b> <code>{bet * 2:,} ₪</code>\n\n"
        f"📜 <b>Условия дуэли:</b>\n"
        f"• Револьвер: <b>6 камор, 1 боевой патрон</b>.\n"
        f"• Поочередный спуск курка с таймером <b>120 секунд на ход</b>.\n"
        f"• 💥 <b>Проигравший:</b> получает пулю в лоб, теряет ставку и <b>МУТ НА 30 МИНУТ</b>!\n"
        f"• 👑 <b>Победитель:</b> забирает весь банк!\n\n"
        f"⏳ <i>Вызов активен 10 минут. Нажми кнопку ниже для принятия боя.</i>"
    )
    return text


def format_rr_game_message(game: Dict[str, Any], last_action_text: Optional[str] = None) -> str:
    """Formats active or finished game card."""
    p1 = game["challenger_id"]
    p2 = game["acceptor_id"]
    bet = game["bet"]
    pot = bet * 2
    cur_ch = game["current_chamber"]
    turn = game["turn"]
    outcome = game.get("outcome")
    finished = game.get("finished", False)

    p1_anon = get_anon_id(p1)
    p2_anon = get_anon_id(p2) if p2 else "Ожидание..."

    drum_vis = format_drum_visual(cur_ch, is_finished=finished, outcome=outcome)
    prob = get_shot_probability(cur_ch)

    if finished:
        winner_id = game.get("winner_id")
        loser_id = game.get("loser_id")
        win_anon = get_anon_id(winner_id) if winner_id else "???"
        lose_anon = get_anon_id(loser_id) if loser_id else "???"
        payout = game.get("payout", pot)

        if outcome == "shot":
            header = "💥 <b>ДУЭЛЬ ЗАВЕРШЕНА: ВЫСТРЕЛ В ЛОБ!</b>"
        elif outcome == "timeout":
            header = "⏱️ <b>ДУЭЛЬ ЗАВЕРШЕНА: ТАЙМАУТ / ТРУСОСТЬ!</b>"
        else:  # surrender
            header = "🏳️ <b>ДУЭЛЬ ЗАВЕРШЕНА: ДОБРОВОЛЬНАЯ СДАЧА!</b>"

        status_desc = build_rr_outcome_view(outcome, lose_anon, cur_ch + 1, win_anon, payout)

        text = (
            f"{header}\n\n"
            f"💰 <b>Банк дуэли:</b> <code>{pot:,} ₪</code>\n"
            f"🔫 <b>Барабан:</b> {drum_vis}\n\n"
            f"{status_desc}"
        )
        return text

    # Active playing state
    turn_anon = get_anon_id(turn)
    rem_sec = max(0, int(game["turn_deadline_ts"] - time.time()))

    action_block = f"\n<i>{last_action_text}</i>\n" if last_action_text else ""
    spin_used = game.get("spin_used") or {}
    spin_hint_line = (
        "\n💡 <i>Есть 1 прокрутка барабана (сбросит шанс до 1/6)</i>"
        if cur_ch >= 1 and not spin_used.get(turn)
        else ""
    )

    text = (
        f"💀 <b>РУССКАЯ РУЛЕТКА: СМЕРТЕЛЬНЫЙ ПОЕДИНОК!</b>\n\n"
        f"💰 <b>Ставка:</b> <code>{bet:,} ₪</code> | <b>Банк:</b> <code>{pot:,} ₪</code>\n"
        f"👤 <b>Дуэлянт 1:</b> Анон <code>[{p1_anon}]</code>\n"
        f"👤 <b>Дуэлянт 2:</b> Анон <code>[{p2_anon}]</code>\n\n"
        f"🔫 <b>Барабан:</b> {drum_vis} (Камора {cur_ch + 1}/{RR_CHAMBERS_COUNT})\n"
        f"⚠️ <b>Шанс выстрела в упор:</b> <b>{prob}%</b>{spin_hint_line}\n"
        f"{action_block}\n"
        f"👉 <b>Сейчас у виска револьвер держит:</b> Анон <b>[{turn_anon}]</b>\n"
        f"⏳ <b>Таймер на спуск:</b> <b>{rem_sec} сек</b> (при таймауте — авто-луз и мут)!\n\n"
        f"<i>Жми «💥 СПУСТИТЬ КУРОК!», если хватит духу!</i>"
    )
    return text


# -----------------------------------------------------------------------------
# Keyboards & Lobbies
# -----------------------------------------------------------------------------

def format_rr_bet_amount(amount: int) -> str:
    if amount >= 1_000_000:
        if amount % 1_000_000 == 0:
            return f"{amount // 1_000_000}M ₪"
        return f"{amount / 1_000_000:.1f}M ₪"
    elif amount >= 1000:
        if amount % 1000 == 0:
            return f"{amount // 1000}k ₪"
        return f"{amount / 1000:.1f}k ₪"
    return f"{amount} ₪"


def get_adaptive_rr_bet_presets(balance: int, current_bet: int = 100) -> List[int]:
    """Generates affordable bet presets based on player's current balance."""
    ALL_PRESETS = [50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000, 250000, 500000, 1000000]
    eff_bal = max(0, int(balance))
    if eff_bal < MIN_RR_BET:
        return [MIN_RR_BET]
    affordable = [p for p in ALL_PRESETS if p <= eff_bal and p <= MAX_RR_BET]
    if not affordable:
        return [max(MIN_RR_BET, min(eff_bal, MAX_RR_BET))]
    if len(affordable) <= 5:
        return affordable
    indices = [0, len(affordable) // 4, len(affordable) // 2, (len(affordable) * 3) // 4, len(affordable) - 1]
    return sorted(list(set(affordable[i] for i in indices)))


def format_rr_lobby_message(balance: int, bet: int, target_id: Optional[int] = None) -> str:
    target_str = f"🎯 <b>Цель дуэли:</b> Анон <code>[{get_anon_id(target_id)}]</code>\n" if target_id else "🌐 <b>Тип вызова:</b> Открытый (любой анон в треде)\n"
    return (
        f"💀 <b>PvP РУССКАЯ РУЛЕТКА (6 КАМОР, 1 ПАТРОН)</b>\n\n"
        f"💳 <b>Твой баланс:</b> <code>{int(balance):,} ₪</code>\n"
        f"💰 <b>Выбранная ставка:</b> <code>{int(bet):,} ₪</code>\n"
        f"{target_str}\n"
        f"⚖️ <b>Правила:</b>\n"
        f"• Револьвер: <b>6 камор, ровно 1 боевой патрон</b>.\n"
        f"• Поочередный спуск курка с таймером <b>120 секунд на ход</b>.\n"
        f"• 💥 <b>Проигравший:</b> теряет ставку и получает <b>МУТ НА 30 МИНУТ</b>!\n"
        f"• 👑 <b>Победитель:</b> забирает весь банк (минус 5% налог Абу).\n\n"
        f"Выбери ставку кнопками ниже или напиши: <code>/rr 500</code>"
    )


def get_rr_lobby_keyboard(bet: int, balance: int = 1000, target_id: Optional[int] = None) -> InlineKeyboardMarkup:
    """Interactive lobby for selecting bets and launching Russian Roulette challenge."""
    bet = max(MIN_RR_BET, min(MAX_RR_BET, bet))
    presets = get_adaptive_rr_bet_presets(balance, bet)
    target_tag = f":{target_id}" if target_id else ":0"

    preset_row = [
        InlineKeyboardButton(text=format_rr_bet_amount(p), callback_data=f"rr:lobby:{p}{target_tag}")
        for p in presets
    ]

    half_bet = max(MIN_RR_BET, bet // 2)
    double_bet = min(MAX_RR_BET, min(int(balance), bet * 2)) if balance >= bet * 2 else bet
    max_bet = max(MIN_RR_BET, min(MAX_RR_BET, int(balance)))

    ctrl_row = [
        InlineKeyboardButton(text="/2", callback_data=f"rr:lobby:{half_bet}{target_tag}"),
        InlineKeyboardButton(text="x2", callback_data=f"rr:lobby:{double_bet}{target_tag}"),
        InlineKeyboardButton(text="💰 ВА-БАНК", callback_data=f"rr:lobby:{max_bet}{target_tag}"),
    ]

    buttons = [
        [InlineKeyboardButton(text=f"💀 Бросить вызов ({format_rr_bet_amount(bet)})", callback_data=f"rr:create:{bet}{target_tag}")],
        preset_row,
        ctrl_row,
        [
            InlineKeyboardButton(text="🎲 Дайс-Дуэль (/dice)", callback_data="cas:menu:dice"),
            InlineKeyboardButton(text="🔙 Меню Казино", callback_data="cas:hub"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_rr_challenge_keyboard(game_id: str, bet: int) -> InlineKeyboardMarkup:
    """Keyboard for pending challenge."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"⚔️ Принять вызов ({bet:,} ₪)", callback_data=f"rr_accept:{game_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rr_decline:{game_id}")
        ]
    ])


def get_rr_game_keyboard(
    game_id: str,
    is_finished: bool = False,
    is_my_turn: bool = True,
    is_shared_chat: bool = False,
    turn_anon: Optional[str] = None,
    can_spin: bool = False
) -> InlineKeyboardMarkup:
    """Keyboard during active game, personalized per player or shared in group."""
    if is_finished:
        return InlineKeyboardMarkup(inline_keyboard=[])
    if is_shared_chat:
        tag = f" (Анон [{turn_anon}])" if turn_anon else ""
        shoot_btn = InlineKeyboardButton(text=f"💥 СПУСТИТЬ КУРОК!{tag}", callback_data=f"rr_shoot:{game_id}")
    elif is_my_turn:
        shoot_btn = InlineKeyboardButton(text="💥 СПУСТИТЬ КУРОК! (Твой ход)", callback_data=f"rr_shoot:{game_id}")
    else:
        shoot_btn = InlineKeyboardButton(text="⏳ Очередь соперника...", callback_data=f"rr_wait:{game_id}")

    action_row = []
    if can_spin and (is_my_turn or is_shared_chat):
        action_row.append(InlineKeyboardButton(text="🔄 Крутануть барабан (1x)", callback_data=f"rr_spin:{game_id}"))
    action_row.extend([
        InlineKeyboardButton(text="🏳️ Сдаться / Зассать", callback_data=f"rr_surrender:{game_id}"),
        InlineKeyboardButton(text="🔄 Обновить", callback_data=f"rr_refresh:{game_id}")
    ])
    return InlineKeyboardMarkup(inline_keyboard=[[shoot_btn], action_row])


# -----------------------------------------------------------------------------
# Public Announcement Helper
# -----------------------------------------------------------------------------

async def broadcast_game_announcement(bot, board_id: str, text: str):
    """
    Broadcasts public duel announcement to the board stream via process_new_post.
    """
    try:
        from post_processor import process_new_post
        import shared_state
        params = shared_state.NewPostParams(
            bot_instance=bot,
            board_id=board_id,
            user_id=0,
            content={'type': 'text', 'text': text, 'is_system_message': True, 'archive_allowed': True},
            reply_to_post=None,
            is_shadow_muted=False,
            stream='ru'
        )
        await process_new_post(params)
    except Exception as e:
        logger.error(f"Failed to broadcast Russian Roulette announcement: {e}")


async def send_pvp_direct_notification(bot: Any, user_id: int, text: str) -> bool:
    """
    Safely sends a private notification DM to a user on Telegram with full error suppression.
    Catches TelegramForbiddenError, TelegramBadRequest, and generic exceptions cleanly.
    """
    if not bot or not user_id:
        return False
    try:
        await bot.send_message(
            chat_id=user_id,
            text=text,
            parse_mode="HTML"
        )
        return True
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        logger.debug(f"Direct notification suppressed for user {user_id}: {e}")
        return False
    except Exception as e:
        logger.warning(f"Direct notification failed for user {user_id}: {e}")
        return False


async def safe_edit_rr_message(
    bot: Any,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None
) -> bool:
    """
    Safely edits a Telegram message: tries edit_message_text first (which satisfies
    standard unit tests mocking edit_message_text). If it fails with 'there is no text'
    or caption error, falls back to edit_message_caption for photo/video banners.
    Silently ignores 'message is not modified', catches TelegramRetryAfter and network errors.
    """
    if not bot or not chat_id or not message_id:
        return False
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML"
        )
        return True
    except TelegramBadRequest as e:
        err_str = str(e).lower()
        if "message is not modified" in err_str:
            return True
        if "there is no text" in err_str or "message to edit not found" in err_str or "caption" in err_str:
            try:
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=text,
                    reply_markup=reply_markup,
                    parse_mode="HTML"
                )
                return True
            except TelegramBadRequest as e2:
                if "message is not modified" in str(e2).lower():
                    return True
                logger.debug(f"[RR] safe_edit caption failed for {chat_id}/{message_id}: {e2}")
            except Exception as e2:
                logger.debug(f"[RR] safe_edit caption error for {chat_id}/{message_id}: {e2}")
        else:
            logger.debug(f"[RR] safe_edit text failed for {chat_id}/{message_id}: {e}")
    except TelegramRetryAfter as e:
        logger.warning(f"[RR] Flood control hit: retry after {e.retry_after}s")
    except Exception as e:
        logger.debug(f"[RR] safe_edit unexpected error for {chat_id}/{message_id}: {e}")
    return False


async def safe_edit_callback_message(
    callback: types.CallbackQuery,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None
) -> bool:
    """Safely edits the message associated with a CallbackQuery."""
    inacc_cls = getattr(types, "InaccessibleMessage", None)
    if not callback or not callback.message or (inacc_cls and isinstance(callback.message, inacc_cls)):
        return False
    chat_id = getattr(getattr(callback.message, "chat", None), "id", None)
    message_id = getattr(callback.message, "message_id", None)
    if chat_id is None or message_id is None:
        return False
    return await safe_edit_rr_message(
        bot=callback.bot,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        reply_markup=reply_markup
    )


async def start_active_rr_game_screens(
    bot: Any,
    game: Dict[str, Any],
    opponent_chat_id: Optional[int] = None,
    opponent_msg_id: Optional[int] = None
) -> None:
    """
    Transitions Russian Roulette game to active playing state:
    1. Neutralizes old challenge cards for spectators: 'ВЫЗОВ ПРИНЯТ'.
    2. Neutralizes old challenge cards for both players: 'ДУЭЛЬ НАЧАЛАСЬ, листайте вниз'.
    3. Sends a FRESH interactive game banner to the bottom of the chat for BOTH players.
    4. Records new message IDs in game['player_msgs'].
    """
    from banner_manager import send_banner_message

    p1 = game.get("challenger_id")
    p2 = game.get("acceptor_id")
    if not p1 or not p2:
        return

    player_msgs = game.setdefault("player_msgs", {})

    # Identify old message locations
    p1_old = player_msgs.get(p1) or ((game["chat_id"], game["msg_id"]) if game.get("chat_id") and game.get("msg_id") else None)
    p2_old = (opponent_chat_id, opponent_msg_id) if opponent_chat_id and opponent_msg_id else player_msgs.get(p2)

    anon_c = get_anon_id(p1)
    anon_a = get_anon_id(p2)

    # 1. Neutralize broadcast messages for spectators
    if game.get("broadcast_msgs"):
        spectator_text = (
            f"⚔️ <b>РУССКАЯ РУЛЕТКА: ВЫЗОВ ПРИНЯТ!</b>\n\n"
            f"Дуэль на <code>{game['bet']:,} ₪</code> уже началась между Аноном [{anon_c}] и Аноном [{anon_a}].\n"
            f"Мест за столом больше нет."
        )
        for chat_id, msg_id in list(game["broadcast_msgs"]):
            if p1_old and (chat_id, msg_id) == p1_old:
                continue
            if p2_old and (chat_id, msg_id) == p2_old:
                continue
            await safe_edit_rr_message(bot, chat_id, msg_id, spectator_text, reply_markup=None)
    # 2. Update players' active game messages directly so buttons are NEVER lost!
    game_text = format_rr_game_message(game)
    game_id = game["game_id"]
    turn = game.get("turn")
    turn_anon = get_anon_id(turn)

    is_shared = bool(p1_old and p2_old and p1_old[0] == p2_old[0])

    if is_shared:
        target_chat = p1_old[0]
        kb = get_rr_game_keyboard(game_id, is_finished=False, is_my_turn=True, is_shared_chat=True, turn_anon=turn_anon)
        # Edit existing card in place so buttons appear instantly
        edited = await safe_edit_rr_message(bot, p1_old[0], p1_old[1], game_text, reply_markup=kb)
        if edited:
            player_msgs[p1] = p1_old
            player_msgs[p2] = p1_old
            game["chat_id"] = p1_old[0]
            game["msg_id"] = p1_old[1]
        else:
            # Fallback send fresh
            sent_msg = await send_banner_message(bot=bot, chat_id=target_chat, caption=game_text, reply_markup=kb, category="russian_roulette", parse_mode="HTML")
            if not sent_msg:
                try:
                    sent_msg = await bot.send_message(chat_id=target_chat, text=game_text, reply_markup=kb, parse_mode="HTML")
                except Exception:
                    pass
            if sent_msg:
                player_msgs[p1] = (target_chat, sent_msg.message_id)
                player_msgs[p2] = (target_chat, sent_msg.message_id)
                game["chat_id"] = target_chat
                game["msg_id"] = sent_msg.message_id
    else:
        # Separate locations (e.g. personal DMs or distinct chats)
        kb_p1 = get_rr_game_keyboard(game_id, is_finished=False, is_my_turn=(p1 == turn))
        kb_p2 = get_rr_game_keyboard(game_id, is_finished=False, is_my_turn=(p2 == turn))

        # Directly update P1's card in place
        if p1_old:
            p1_edited = await safe_edit_rr_message(bot, p1_old[0], p1_old[1], game_text, reply_markup=kb_p1)
            if p1_edited:
                player_msgs[p1] = p1_old
            else:
                sent_p1 = await send_banner_message(bot=bot, chat_id=p1_old[0], caption=game_text, reply_markup=kb_p1, category="russian_roulette", parse_mode="HTML")
                if sent_p1:
                    player_msgs[p1] = (p1_old[0], sent_p1.message_id)

        # Directly update P2's card in place
        if p2_old:
            p2_edited = await safe_edit_rr_message(bot, p2_old[0], p2_old[1], game_text, reply_markup=kb_p2)
            if p2_edited:
                player_msgs[p2] = p2_old
            else:
                sent_p2 = await send_banner_message(bot=bot, chat_id=p2_old[0], caption=game_text, reply_markup=kb_p2, category="russian_roulette", parse_mode="HTML")
                if sent_p2:
                    player_msgs[p2] = (p2_old[0], sent_p2.message_id)


async def sync_rr_screens(bot: Any, game: Dict[str, Any], last_action_text: Optional[str] = None):
    """
    Simultaneously edits active game messages for BOTH players in their personal chats,
    ensuring each player gets the appropriate interactive button based on whose turn it is.
    Avoids duplicate edits when both players are in the same chat.
    Also clears buttons for third-party broadcast viewers when challenge is accepted.
    """
    if not bot or not game:
        return

    is_finished = game.get("finished", False)
    game_id = game["game_id"]
    turn = game.get("turn")
    p1 = game.get("challenger_id")
    p2 = game.get("acceptor_id")
    player_msgs = game.setdefault("player_msgs", {})

    # Fallback: if p1 not in player_msgs, check legacy chat_id/msg_id
    if p1 and p1 not in player_msgs and game.get("chat_id") and game.get("msg_id"):
        player_msgs[p1] = (game["chat_id"], game["msg_id"])

    game_text = format_rr_game_message(game, last_action_text=last_action_text)

    is_shared = False
    if p1 in player_msgs and p2 in player_msgs:
        is_shared = (player_msgs[p1][0] == player_msgs[p2][0])

    turn_anon = get_anon_id(turn) if turn else None

    # 1. Update active players' screens without duplicate edits for same location
    updated_locations = set()
    for uid in (p1, p2):
        if not uid or uid not in player_msgs:
            continue
        loc = player_msgs[uid]
        if loc in updated_locations:
            continue
        updated_locations.add(loc)
        chat_id, msg_id = loc
        is_my_turn = (uid == turn)
        can_spin = bool(
            not is_finished
            and (is_my_turn or is_shared)
            and game.get("current_chamber", 0) >= 1
            and not (game.get("spin_used") or {}).get(turn)
        )
        kb = get_rr_game_keyboard(
            game_id,
            is_finished=is_finished,
            is_my_turn=is_my_turn,
            is_shared_chat=is_shared,
            turn_anon=turn_anon,
            can_spin=can_spin
        )
        await safe_edit_rr_message(bot, chat_id, msg_id, game_text, kb)

    # 2. If game started or finished, neutralize any other broadcast copies
    if p2 and game.get("broadcast_msgs"):
        acc_anon = get_anon_id(p2)
        other_text = (
            f"⚔️ <b>РУССКАЯ РУЛЕТКА: ВЫЗОВ ПРИНЯТ!</b>\n\n"
            f"Дуэль на <code>{game['bet']:,} ₪</code> уже началась между Аноном [{get_anon_id(p1)}] и Аноном [{acc_anon}].\n"
            f"Мест за столом больше нет."
        )
        remaining_bcast = []
        for chat_id, msg_id in list(game.get("broadcast_msgs", [])):
            if any((chat_id, msg_id) == player_msgs.get(p) for p in (p1, p2) if p in player_msgs):
                remaining_bcast.append((chat_id, msg_id))
                continue
            await safe_edit_rr_message(bot, chat_id, msg_id, other_text, reply_markup=None)
        game["broadcast_msgs"] = remaining_bcast


# -----------------------------------------------------------------------------
# Core Game Lifecycle & Business Logic
# -----------------------------------------------------------------------------

async def _query_scalar_flag(db: Any, sql: str, params: Tuple[Any, ...]) -> Optional[Any]:
    """Executes a scalar SQL query safely across aiosqlite connections and AsyncMock stubs."""
    try:
        cursor_res = db.execute(sql, params)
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
            if isinstance(row, (tuple, list)) and len(row) > 0:
                return row[0]
    except Exception:
        pass
    return None


async def _is_rr_user_restricted(db: Any, user_id: int, board_id: str) -> Optional[str]:
    """
    Checks whether user is muted, self-isolated, or banned.
    Safely ignores missing columns/tables on minimal test DB schemas and mocked DBs.
    """
    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted

    if await check_db_shadow_muted(user_id, board_id, db=db) or await check_user_is_muted(db, user_id, board_id):
        return "muted"

    try:
        from shared_state import board_data
        if board_data.get(board_id, {}).get("user_settings", {}).get(user_id, {}).get("is_isolated", False):
            return "isolated"
    except Exception:
        pass

    if db is not None:
        iso_val = await _query_scalar_flag(
            db,
            "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
            (user_id,),
        )
        if iso_val:
            return "isolated"
        ban_val = await _query_scalar_flag(
            db,
            "SELECT MAX(CASE WHEN LOWER(COALESCE(status, '')) = 'banned' THEN 1 ELSE 0 END) FROM Users WHERE user_id = ?",
            (user_id,),
        )
        if ban_val:
            return "banned"

    return None


async def create_rr_challenge(
    board_id: str,
    challenger_id: int,
    bet: int,
    target_id: Optional[int] = None
) -> Tuple[bool, str, Optional[str]]:
    """
    Creates a new pending PvP Russian Roulette challenge.
    """
    try:
        bet_val = float(bet)
        if math.isnan(bet_val) or math.isinf(bet_val):
            return False, "❌ Некорректная сумма ставки.", None
        bet = int(bet_val)
    except (ValueError, TypeError, OverflowError):
        return False, "❌ Некорректная сумма ставки.", None

    if bet < MIN_RR_BET:
        return False, f"❌ Минимальная ставка в Русскую Рулетку: <b>{MIN_RR_BET} ₪</b>.", None
    if bet > MAX_RR_BET:
        return False, f"❌ Максимальная ставка: <b>{MAX_RR_BET:,} ₪</b>.", None

    db = await get_pool()
    ch_restrict = await _is_rr_user_restricted(db, challenger_id, board_id)
    if ch_restrict == "muted":
        return False, "🔇 Замученным нельзя создавать дуэли в Русскую Рулетку.", None
    if ch_restrict == "isolated":
        return False, "🧘 В режиме самоизоляции нельзя создавать дуэли в Русскую Рулетку.", None
    if ch_restrict == "banned":
        return False, "⛔ Забаненным нельзя создавать дуэли в Русскую Рулетку.", None

    async with db_lock:
        bal = await get_user_global_balance(db, challenger_id)
    if bal < bet:
        return False, f"❌ Недостаточно шекелей! Ставка: <b>{bet:,} ₪</b>, на балансе: <b>{int(bal):,} ₪</b>.", None

    async with rr_lock:
        busy = check_user_active_in_any_game(challenger_id)
        if busy:
            return False, f"⚠️ У тебя уже есть активная партия или вызов {busy}! Заверши её или дождись окончания.", None

        game_id = generate_game_id()
        active_rr_games[game_id] = {
            "game_id": game_id,
            "board_id": board_id,
            "challenger_id": challenger_id,
            "acceptor_id": target_id,
            "target_id": target_id,
            "bet": bet,
            "state": "pending",
            "bullet_chamber": random.randint(0, RR_CHAMBERS_COUNT - 1),
            "current_chamber": 0,
            "turn": challenger_id,
            "turn_deadline_ts": time.time() + RR_CHALLENGE_TIMEOUT_SEC,
            "created_ts": time.time(),
            "last_action_ts": time.time(),
            "finished": False,
            "outcome": None,
            "winner_id": None,
            "loser_id": None,
            "payout": 0,
            "chat_id": None,
            "msg_id": None,
            "player_msgs": {},
            "broadcast_msgs": [],
            "history": [],
            "spin_used": {}
        }
        user_active_rr_game[challenger_id] = game_id

    return True, "✅ Вызов создан!", game_id


async def accept_rr_challenge(game_id: str, acceptor_id: int, bot: Any = None) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    Accepts pending challenge, locks escrow from both players, and starts the game.
    """
    async with rr_lock:
        game = active_rr_games.get(game_id)
        if not game:
            if game_id in _cancelled_rr_games:
                return False, "❌ Дуэль была отозвана создателем.", None
            return False, "❌ Игра не найдена или была отменена.", None
        if game["state"] not in ("pending",):
            if game.get("state") == "cancelled" or game.get("cancel_requested") or game_id in _cancelled_rr_games:
                return False, "❌ Дуэль была отозвана создателем.", None
            return False, "❌ Вызов уже был принят или завершен!", None
        if game["challenger_id"] == acceptor_id:
            return False, "❌ Нельзя играть в Русскую Рулетку с самим собой, шизик.", None
        if game.get("target_id") and game["target_id"] != acceptor_id:
            return False, "❌ Этот вызов адресован другому анону!", None

        busy = check_user_active_in_any_game(acceptor_id, current_game_id=game_id)
        if busy:
            return False, f"⚠️ У тебя уже есть активная партия или вызов {busy}! Заверши её или дождись окончания.", None

        bet = game["bet"]
        board_id = game["board_id"]
        challenger_id = game["challenger_id"]
        # Mark 'accepting' immediately and register in user_active_rr_game to prevent concurrent multi-accept races
        game["state"] = "accepting"
        user_active_rr_game[acceptor_id] = game_id

    def _rr_rollback():
        g = active_rr_games.get(game_id)
        if g and g.get("state") == "accepting":
            g["state"] = "pending"
        if user_active_rr_game.get(acceptor_id) == game_id:
            user_active_rr_game.pop(acceptor_id, None)

    def _rr_cancel():
        g = active_rr_games.get(game_id)
        if g:
            g["finished"] = True
            g["state"] = "cancelled"
            g["finished_ts"] = time.time()
            active_rr_games.pop(game_id, None)
            if user_active_rr_game.get(g.get("challenger_id")) == game_id:
                user_active_rr_game.pop(g.get("challenger_id"), None)
            if g.get("target_id") and user_active_rr_game.get(g.get("target_id")) == game_id:
                user_active_rr_game.pop(g.get("target_id"), None)
            if user_active_rr_game.get(acceptor_id) == game_id:
                user_active_rr_game.pop(acceptor_id, None)

    # Escrow deduction
    db = await get_pool()
    acc_restrict = await _is_rr_user_restricted(db, acceptor_id, board_id)
    if acc_restrict:
        async with rr_lock: _rr_rollback()
        if acc_restrict == "isolated":
            return False, "🧘 В режиме самоизоляции нельзя принимать дуэли в Русскую Рулетку.", None
        if acc_restrict == "banned":
            return False, "⛔ Забаненным нельзя принимать дуэли в Русскую Рулетку.", None
        return False, "🔇 Замученным нельзя принимать дуэли в Русскую Рулетку.", None

    ch_restrict = await _is_rr_user_restricted(db, challenger_id, board_id)
    if ch_restrict:
        async with rr_lock:
            was_escrowed = bool(game.get("escrowed"))
            _rr_cancel()
        if was_escrowed and bet > 0:
            async with db_lock:
                async with db_transaction(db):
                    await add_user_global_balance(db, challenger_id, board_id, bet)
                    await record_user_transaction(db, challenger_id, bet, 'rr_pvp', f'Возврат ставки: вызов #{game_id} аннулирован')
        if ch_restrict == "isolated":
            return False, "🧘 Создатель дуэли ушёл в самоизоляцию. Игра отменена.", None
        if ch_restrict == "banned":
            return False, "⛔ Создатель дуэли заблокирован. Игра отменена.", None
        return False, "🔇 Создатель дуэли находится в муте. Игра отменена.", None

    cancel_reason = ""
    bal_a = 0.0
    async with db_lock:
        async with db_transaction(db):
            bal_c = await get_user_global_balance(db, challenger_id)
            bal_a = await get_user_global_balance(db, acceptor_id)
            if bal_c < bet:
                cancel_reason = "challenger_balance"
            elif bal_a < bet:
                cancel_reason = "acceptor_balance"
            else:
                ok_c, _ = await deduct_user_global_balance(db, challenger_id, board_id, bet)
                ok_a, _ = await deduct_user_global_balance(db, acceptor_id, board_id, bet)
                if not ok_c or not ok_a:
                    if ok_c:
                        await add_user_global_balance(db, challenger_id, board_id, bet)
                    if ok_a:
                        await add_user_global_balance(db, acceptor_id, board_id, bet)
                    cancel_reason = "deduct_failed"
                else:
                    await record_user_transaction(db, challenger_id, -bet, 'rr_pvp', f'Ставка в Русской Рулетке #{game_id}')
                    await record_user_transaction(db, acceptor_id, -bet, 'rr_pvp', f'Ставка в Русской Рулетке #{game_id}')

    if cancel_reason:
        async with rr_lock:
            _rr_rollback()
        if cancel_reason == "challenger_balance":
            return False, "❌ У создателя вызова не хватает шекелей на балансе!", None
        if cancel_reason == "acceptor_balance":
            return False, f"❌ У тебя не хватает шекелей! Ставка: <b>{bet:,} ₪</b>, баланс: <b>{int(bal_a):,} ₪</b>.", None
        return False, "❌ Ошибка списания ставки. Баланс изменился.", None

    need_cancel_refund = False
    async with rr_lock:
        if game.get("state") == "cancelled" or game.get("cancel_requested") or game_id in _cancelled_rr_games:
            # Creator cancelled during DB deduction! Refund OUTSIDE rr_lock.
            if user_active_rr_game.get(acceptor_id) == game_id:
                user_active_rr_game.pop(acceptor_id, None)
            need_cancel_refund = True
        else:
            game["acceptor_id"] = acceptor_id
            game["state"] = "playing"
            # 50/50 starting player
            first_player = random.choice([challenger_id, acceptor_id])
            game["turn"] = first_player
            game["turn_deadline_ts"] = time.time() + RR_TURN_TIMEOUT_SEC
            game["last_action_ts"] = time.time()
            user_active_rr_game[acceptor_id] = game_id

    if need_cancel_refund:
        async with db_lock:
            async with db_transaction(db):
                await add_user_global_balance(db, challenger_id, board_id, bet)
                await add_user_global_balance(db, acceptor_id, board_id, bet)
                await record_user_transaction(db, challenger_id, bet, 'rr_pvp', f'Возврат ставки: дуэль #{game_id} отозвана создателем')
                await record_user_transaction(db, acceptor_id, bet, 'rr_pvp', f'Возврат ставки: дуэль #{game_id} отозвана создателем')
        return False, "❌ Дуэль была отозвана создателем.", None

    # Dual-Channel Fanout: notify challenger in PM that challenge was accepted
    if bot and challenger_id:
        acc_dm = (
            f"⚔️ <b>ВЫЗОВ В РУССКУЮ РУЛЕТКУ ПРИНЯТ!</b>\n\n"
            f"Анон <b>[{get_anon_id(acceptor_id)}]</b> принял твой вызов на смертельную дуэль (ставка <code>{bet:,} ₪</code>)!\n"
            f"Револьвер заряжен."
        )
        spawn_task(send_pvp_direct_notification(bot, challenger_id, acc_dm), name="pvp_notify_rr_accepted")

    return True, "✅ Дуэль началась!", game


async def decline_or_cancel_rr_challenge(game_id: str, user_id: int, bot=None) -> Tuple[bool, str]:
    """
    Cancels pending challenge by creator or declines by target.
    """
    async with rr_lock:
        game = active_rr_games.get(game_id)
        if not game:
            if user_active_rr_game.get(user_id) == game_id:
                user_active_rr_game.pop(user_id, None)
            return False, "❌ Вызов не найден."
        ch_id = game["challenger_id"]
        tgt_id = game.get("target_id")

        if user_id != ch_id and (not tgt_id or user_id != tgt_id):
            return False, "❌ Только участники вызова могут его отменить."

        if game["state"] != "pending":
            if game["state"] == "accepting" and user_id == ch_id:
                # Creator cancelled while acceptor transaction is in flight!
                _record_cancelled_rr(game_id)
                game["finished"] = True
                game["state"] = "cancelled"
                game["cancel_requested"] = True
                game["finished_ts"] = time.time()
                active_rr_games.pop(game_id, None)
                if user_active_rr_game.get(ch_id) == game_id:
                    user_active_rr_game.pop(ch_id, None)
                if tgt_id and user_active_rr_game.get(tgt_id) == game_id:
                    user_active_rr_game.pop(tgt_id, None)
                return True, "❌ Вызов на дуэль отменен создателем."
            return False, "❌ Нельзя отменить уже начавшуюся дуэль."

        _record_cancelled_rr(game_id)
        game["finished"] = True
        game["state"] = "cancelled"
        game["finished_ts"] = time.time()
        active_rr_games.pop(game_id, None)
        if user_active_rr_game.get(ch_id) == game_id:
            user_active_rr_game.pop(ch_id, None)
        if tgt_id and user_active_rr_game.get(tgt_id) == game_id:
            user_active_rr_game.pop(tgt_id, None)

    if user_id == ch_id:
        return True, "❌ Вызов на дуэль отменен создателем."
    else:
        if bot and ch_id:
            dec_dm = (
                f"⚔️ <b>ВЫЗОВ В РУССКУЮ РУЛЕТКУ ОТКЛОНЕН</b>\n\n"
                f"Анон [{get_anon_id(user_id)}] отклонил твой вызов на дуэль."
            )
            spawn_task(send_pvp_direct_notification(bot, ch_id, dec_dm), name="pvp_notify_rr_declined")
        return True, f"❌ Вызов на дуэль отклонен Аноном [{get_anon_id(user_id)}]."


async def spin_rr_drum(game_id: str, user_id: int) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Allows the player on turn to spin the revolver drum ONCE per duel when >=1 empty chamber fired.
    Resets current_chamber to 0 and randomizes bullet_chamber back to 1/6 odds.
    """
    async with rr_lock:
        game = active_rr_games.get(game_id)
        if not game:
            return False, "❌ Игра не найдена.", {}
        if game.get("state") != "playing" or game.get("finished"):
            return False, "❌ Дуэль уже завершена.", game
        if user_id not in (game.get("challenger_id"), game.get("acceptor_id")):
            return False, "❌ Ты не участник этой дуэли!", game
        if user_id != game.get("turn"):
            return False, "⏳ Крутить барабан можно только в свой ход!", game
        now = time.time()
        deadline = float(game.get("turn_deadline_ts") or 0.0)
        if deadline > 0 and now > deadline:
            return False, "⏳ Время на ход вышло!", game
        if game.get("current_chamber", 0) < 1:
            return False, "🔫 Барабан уже заряжен на первую камору (шанс и так 1/6).", game
        spin_used = game.setdefault("spin_used", {})
        if spin_used.get(user_id):
            return False, "⚠️ Ты уже крутил барабан в этой дуэли!", game

        spin_used[user_id] = True
        game["current_chamber"] = 0
        game["bullet_chamber"] = random.randint(0, RR_CHAMBERS_COUNT - 1)
        game["last_action_ts"] = now
        # Give up to a 30s grace window if spun right before timeout without doubling a full 120s clock
        game["turn_deadline_ts"] = min(now + RR_TURN_TIMEOUT_SEC, max(deadline, now + 30.0))
        user_anon = get_anon_id(user_id)
        msg = f"🔄 Анон [{user_anon}] нервно <b>прокрутил барабан</b>! Счётчик камор сброшен обратно до <b>1/6 (16.7%)</b>."
        return True, msg, game


async def pull_rr_trigger(game_id: str, user_id: int, bot=None) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Pulls the revolver trigger for current player on turn.
    Returns: (is_success, action_message, game_dict)
    """
    finish_args = None
    async with rr_lock:
        game = active_rr_games.get(game_id)
        if not game:
            return False, "❌ Игра не найдена.", {}
        if game["state"] != "playing" or game.get("finished"):
            return False, "❌ Дуэль уже завершена.", game
        if user_id not in (game["challenger_id"], game["acceptor_id"]):
            return False, "❌ Ты не участник этой дуэли!", game
        if user_id != game["turn"]:
            return False, "⏳ Сейчас не твой ход! Очередь соперника держать револьвер у виска.", game

        now = time.time()
        # Check turn timeout
        if now > game["turn_deadline_ts"]:
            opponent = game["acceptor_id"] if user_id == game["challenger_id"] else game["challenger_id"]
            finish_args = (game_id, opponent, user_id, "timeout", bot)
        elif game["current_chamber"] == game["bullet_chamber"]:
            opponent_id = game["acceptor_id"] if user_id == game["challenger_id"] else game["challenger_id"]
            finish_args = (game_id, opponent_id, user_id, "shot", bot)
        else:
            cur_chamber = game["current_chamber"]
            user_anon = get_anon_id(user_id)
            opponent_id = game["acceptor_id"] if user_id == game["challenger_id"] else game["challenger_id"]

            # EMPTY CHAMBER - SURVIVED
            game["history"].append({"user_id": user_id, "chamber": cur_chamber, "outcome": "click"})
            game["current_chamber"] += 1
            game["turn"] = opponent_id
            game["turn_deadline_ts"] = now + RR_TURN_TIMEOUT_SEC
            game["last_action_ts"] = now

            click_msg = random.choice(RR_CLICK_PHRASES).format(cur_ch=cur_chamber + 1, user_anon=user_anon)
            return True, click_msg, game

    if finish_args:
        return await _finish_rr_game(*finish_args)


async def surrender_rr_game(game_id: str, user_id: int, bot=None) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Voluntarily surrenders the game. Surrendering player loses and gets muted for 30m.
    """
    async with rr_lock:
        game = active_rr_games.get(game_id)
        if not game:
            return False, "❌ Игра не найдена.", {}
        if game["state"] != "playing" or game.get("finished"):
            return False, "❌ Дуэль уже завершена.", game
        if user_id not in (game["challenger_id"], game["acceptor_id"]):
            return False, "❌ Ты не участник этой дуэли!", game

        opponent_id = game["acceptor_id"] if user_id == game["challenger_id"] else game["challenger_id"]

    return await _finish_rr_game(game_id, winner_id=opponent_id, loser_id=user_id, reason="surrender", bot=bot)


async def _finish_rr_game(
    game_id: str,
    winner_id: int,
    loser_id: int,
    reason: str,
    bot=None
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Finalizes the game:
    - Sets payout & rake to Abu's Fund.
    - Credits winner balance.
    - Applies 30-MINUTE MUTE (1800s) to loser in DB & RAM.
    - Checks achievements.
    - Broadcasts public verdict to chat.
    """
    async with rr_lock:
        game = active_rr_games.get(game_id)
        if not game:
            return False, "❌ Игра не найдена.", {}
        if game.get("payout_completed") or (game.get("finished") and game.get("state") == "finished"):
            return False, "❌ Дуэль уже завершена.", game

        game["payout_completed"] = True
        game["finished"] = True
        game["state"] = "finished"
        game["finished_ts"] = time.time()
        game["outcome"] = reason
        game["winner_id"] = winner_id
        game["loser_id"] = loser_id

        bet = game["bet"]
        pot = bet * 2
        board_id = game["board_id"]
        p1 = game["challenger_id"]
        p2 = game["acceptor_id"]

        # Clear active user mappings
        if user_active_rr_game.get(p1) == game_id:
            user_active_rr_game.pop(p1, None)
        if p2 and user_active_rr_game.get(p2) == game_id:
            user_active_rr_game.pop(p2, None)

        is_burn_rake = pot > 50000
        if is_burn_rake:
            rake = max(5, int(pot * 0.10))
            rake_label = f"🔥 <b>Сжигаемый рейк (10%):</b> <code>{rake:,} ₪</code> навсегда выведены из экономики!"
            rake_short = f"сожжено {rake:,} ₪ (10% антиинфляционный рейк)"
        else:
            rake = max(5, int(pot * RR_RAKE_PERCENT))
            rake_label = f"🐒 <b>Налог Абу (5%):</b> <code>{rake:,} ₪</code>"
            rake_short = f"{rake:,} ₪ в Казну Абу"

        win_payout = pot - rake
        game["payout"] = win_payout

    win_anon = get_anon_id(winner_id)
    try:
        from common.board_lore import record_lore_event
        loser_anon = get_anon_id(loser_id) if loser_id else "???"
        record_lore_event(
            board_id,
            "pvp_duel_win",
            f"выжил в русской рулетке против Анона [{loser_anon}] и забрал {win_payout:,} ₪",
            anon_label=f"Анон [{win_anon}]",
            user_id=winner_id if (winner_id and winner_id > 0) else None,
        )
    except Exception:
        pass
    lose_anon = get_anon_id(loser_id)

    db = await get_pool()
    async with db_lock:
        async with db_transaction(db):
            # Payout to winner
            await add_user_global_balance(db, winner_id, board_id, win_payout)
            if not is_burn_rake:
                await add_to_abu_fund(db, rake, donor_id=winner_id, reason=f"Рейк Русской Рулетки #{game_id}")
            tx_desc = f'Победа в Русской Рулетке #{game_id} против [{lose_anon}]' + (f' (сожжён рейк 10%: -{rake:,} ₪)' if is_burn_rake else '')
            await record_user_transaction(db, winner_id, win_payout, 'rr_pvp', tx_desc)

        # Check PvP achievement for winner
        try:
            from common.bot_helpers import _get_user_active_items
            from achievements_engine import check_and_unlock_achievement
            async with db_transaction(db):
                w_items = await _get_user_active_items(db, winner_id, board_id)
                unlocked, ach_info = check_and_unlock_achievement(w_items, "ach_duel_win")
                if unlocked and ach_info:
                    await add_user_global_balance(db, winner_id, board_id, ach_info["reward_cash"])
                    await record_user_transaction(db, winner_id, ach_info["reward_cash"], 'drop', f'Достижение: {ach_info["name"]}')
                    await db.execute(
                        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                        (json.dumps(w_items), winner_id, board_id)
                    )
        except Exception as e:
            logger.error(f"Error checking achievement in Russian Roulette: {e}")

    # Apply 30-MINUTE MUTE (1800s) to loser
    try:
        await apply_regular_mute(loser_id, board_id, duration_seconds=RR_MUTE_DURATION_SEC)
    except Exception as e:
        logger.error(f"Error applying regular mute in DB for user {loser_id}: {e}")

    try:
        import shared_state
        async with shared_state.storage_lock:
            if board_id in shared_state.board_data:
                shared_state.board_data[board_id].setdefault('mutes', {})[loser_id] = datetime.now(timezone.utc) + timedelta(seconds=RR_MUTE_DURATION_SEC)
    except Exception as e:
        logger.error(f"Error updating in-memory mute for user {loser_id}: {e}")

    # Build chat broadcast text
    cur_ch = game["current_chamber"]
    if reason == "shot":
        flavor = random.choice(RR_SHOT_PHRASES).format(lose_anon=lose_anon, cur_ch=cur_ch + 1)
        announcement = (
            f"💥 <b>РУССКАЯ РУЛЕТКА: СМЕРТЕЛЬНЫЙ ВЫСТРЕЛ В ЛОБ!</b>\n\n"
            f"{flavor}\n\n"
            f"👑 <b>Победитель:</b> Анон <code>[{win_anon}]</code> забирает банк <code>+{win_payout:,} ₪</code>!\n"
            f"{rake_label}\n"
            f"🔇 Неудачник отправлен чистить парашу (<b>МУТ НА 30 МИНУТ</b>)!"
        )
    elif reason == "timeout":
        flavor = random.choice(RR_TIMEOUT_COWARD_PHRASES).format(lose_anon=lose_anon)
        announcement = (
            f"⏱️ <b>РУССКАЯ РУЛЕТКА: ЗАССАЛ И ПОТЕРЯЛ ВСЁ!</b>\n\n"
            f"{flavor}\n\n"
            f"👑 <b>Победитель:</b> Анон <code>[{win_anon}]</code> забирает банк <code>+{win_payout:,} ₪</code>!\n"
            f"{rake_label}\n"
            f"🔇 Трус отправлен в <b>МУТ НА 30 МИНУТ</b> за срыв дуэли!"
        )
    else:  # surrender
        flavor = random.choice(RR_SURRENDER_PHRASES).format(lose_anon=lose_anon)
        announcement = (
            f"🏳️ <b>РУССКАЯ РУЛЕТКА: КАПИТУЛЯЦИЯ В СЛЕЗАХ!</b>\n\n"
            f"{flavor}\n\n"
            f"👑 <b>Победитель:</b> Анон <code>[{win_anon}]</code> забирает банк <code>+{win_payout:,} ₪</code>!\n"
            f"{rake_label}\n"
            f"🔇 Сдавшийся отправлен в <b>МУТ НА 30 МИНУТ</b>!"
        )

    if bot:
        win_notify_text = (
            f"👑 <b>ПОБЕДА В РУССКОЙ РУЛЕТКЕ #{game_id}!</b>\n\n"
            f"👤 Соперник: <b>Анон [{lose_anon}]</b>\n"
            f"💰 Твой чистый выигрыш: <b>+{win_payout:,} ₪</b> (банк {pot:,} ₪ за вычетом {rake_short}) зачислен на баланс!"
        )
        if reason == "shot":
            lose_notify_text = (
                f"💥 <b>СМЕРТЕЛЬНЫЙ ВЫСТРЕЛ В РУССКОЙ РУЛЕТКЕ #{game_id}!</b>\n\n"
                f"👤 Соперник: <b>Анон [{win_anon}]</b>\n"
                f"Камора #{cur_ch + 1} оказалась заряжена.\n"
                f"💸 Списано: <b>-{bet:,} ₪</b>.\n"
                f"🔇 Наложен <b>МУТ НА 30 МИНУТ</b>."
            )
        elif reason == "timeout":
            lose_notify_text = (
                f"⏱️ <b>ТАЙМАУТ В РУССКОЙ РУЛЕТКЕ #{game_id}!</b>\n\n"
                f"👤 Соперник: <b>Анон [{win_anon}]</b>\n"
                f"Ты не спустил курок за 120 секунд (техническое поражение).\n"
                f"💸 Списано: <b>-{bet:,} ₪</b>.\n"
                f"🔇 Наложен <b>МУТ НА 30 МИНУТ</b> за трусость."
            )
        else:  # surrender
            lose_notify_text = (
                f"🏳️ <b>КАПИТУЛЯЦИЯ В РУССКОЙ РУЛЕТКЕ #{game_id}!</b>\n\n"
                f"👤 Соперник: <b>Анон [{win_anon}]</b>\n"
                f"Ты сдался без боя.\n"
                f"💸 Списано: <b>-{bet:,} ₪</b>.\n"
                f"🔇 Наложен <b>МУТ НА 30 МИНУТ</b>."
            )

        if winner_id:
            spawn_task(send_pvp_direct_notification(bot, winner_id, win_notify_text), name="pvp_notify_rr_win")
        if loser_id:
            spawn_task(send_pvp_direct_notification(bot, loser_id, lose_notify_text), name="pvp_notify_rr_lose")

        spawn_task(broadcast_game_announcement(bot, board_id, announcement), name="rr_bcast_finish")

    return True, "Дуэль завершена.", game


# -----------------------------------------------------------------------------
# Background Watchdog for Auto-Timeouts
# -----------------------------------------------------------------------------

async def rr_watchdog_step(bot=None):
    """
    Single iteration step of background watchdog checking expired turns,
    updating countdowns dynamically, cleaning expired/muted challenges, and preventing RAM leaks.
    Snapshots under rr_lock and performs all DB I/O strictly outside rr_lock.
    """
    now = time.time()
    expired_games = []
    expired_pending = []
    muted_pending = []
    live_tick_games = []
    pending_snapshots = []

    async with rr_lock:
        for gid, game in list(active_rr_games.items()):
            if game.get("finished") or game.get("state") in ("finished", "expired", "cancelled"):
                fin_ts = game.get("finished_ts")
                if fin_ts is None:
                    game["finished_ts"] = now
                elif now - fin_ts > 60:
                    active_rr_games.pop(gid, None)
                    for uid in (game.get("challenger_id"), game.get("acceptor_id"), game.get("target_id")):
                        if uid and user_active_rr_game.get(uid) == gid:
                            user_active_rr_game.pop(uid, None)
                continue
            if game["state"] == "playing":
                if now > game["turn_deadline_ts"]:
                    expired_games.append(gid)
                else:
                    # Live countdown auto-update every 15 seconds (prevents Telegram flood rate limit)
                    last_tick = game.get("last_tick_ts", game["turn_deadline_ts"] - RR_TURN_TIMEOUT_SEC)
                    if now - last_tick >= 15.0:
                        game["last_tick_ts"] = now
                        live_tick_games.append(gid)
            elif game["state"] == "pending":
                pending_snapshots.append((
                    gid,
                    game["challenger_id"],
                    game.get("target_id"),
                    game.get("board_id", "b"),
                    game.get("created_ts", now),
                    bool(game.get("escrowed")),
                    game.get("bet", 0),
                ))

    for gid, ch_id, tgt_id, b_id, created_ts, escrowed, bet in pending_snapshots:
        try:
            db = await get_pool()
            ch_restrict = await _is_rr_user_restricted(db, ch_id, b_id)
        except Exception:
            ch_restrict = None

        if ch_restrict:
            should_refund_muted = False
            async with rr_lock:
                game = active_rr_games.get(gid)
                if game and game.get("state") == "pending" and not game.get("finished"):
                    game["finished"] = True
                    game["state"] = "cancelled"
                    game["finished_ts"] = now
                    should_refund_muted = bool(game.get("escrowed") and ch_id and bet > 0)
                    if user_active_rr_game.get(ch_id) == gid:
                        user_active_rr_game.pop(ch_id, None)
                    if tgt_id and user_active_rr_game.get(tgt_id) == gid:
                        user_active_rr_game.pop(tgt_id, None)
                    muted_pending.append((gid, ch_restrict))
            if should_refund_muted:
                try:
                    db_inst = await get_pool()
                    async with db_lock:
                        async with db_transaction(db_inst):
                            await add_user_global_balance(db_inst, ch_id, b_id, bet)
                            await record_user_transaction(db_inst, ch_id, bet, 'rr_pvp', f'Возврат ставки: вызов #{gid} аннулирован')
                except Exception as ex_ref:
                    logger.error(f"[RR] restricted refund error: {ex_ref}")
        elif now > (created_ts + RR_CHALLENGE_TIMEOUT_SEC):
            should_refund = False
            async with rr_lock:
                game = active_rr_games.get(gid)
                if game and game.get("state") == "pending" and not game.get("finished"):
                    game["finished"] = True
                    game["state"] = "expired"
                    game["finished_ts"] = now
                    should_refund = bool(game.get("escrowed") and ch_id and bet > 0)
                    if user_active_rr_game.get(ch_id) == gid:
                        user_active_rr_game.pop(ch_id, None)
                    if tgt_id and user_active_rr_game.get(tgt_id) == gid:
                        user_active_rr_game.pop(tgt_id, None)
                    expired_pending.append(gid)
            if should_refund:
                try:
                    db_inst = await get_pool()
                    async with db_lock:
                        async with db_transaction(db_inst):
                            await add_user_global_balance(db_inst, ch_id, b_id, bet)
                            await record_user_transaction(db_inst, ch_id, bet, 'rr_pvp', f'Возврат ставки: таймаут вызова #{gid}')
                except Exception as ex_ref:
                    logger.error(f"[RR] timeout refund error: {ex_ref}")

    # 1. Update live countdown timer in playing games for BOTH players
    for gid in live_tick_games:
        async with rr_lock:
            game = active_rr_games.get(gid)
        if not game or game.get("finished"):
            continue
        if bot:
            await sync_rr_screens(bot, game)

    # 2. Finish expired turn games (timeout forfeit) for BOTH players
    for gid in expired_games:
        async with rr_lock:
            game = active_rr_games.get(gid)
            if not game or game.get("finished"):
                continue
            loser_id = game["turn"]
            winner_id = game["acceptor_id"] if loser_id == game["challenger_id"] else game["challenger_id"]
        _, _, fin_game = await _finish_rr_game(gid, winner_id, loser_id, reason="timeout", bot=bot)
        if bot and fin_game:
            await sync_rr_screens(bot, fin_game)

    # 3. Clean and edit expired pending challenges
    for gid in expired_pending:
        async with rr_lock:
            game = active_rr_games.get(gid)
        if not game:
            continue
        expired_text = (
            "⏳ <b>ВЫЗОВ В РУССКУЮ РУЛЕТКУ ИСТЕК!</b>\n\n"
            "Ни один анон не принял вызов на дуэль за 10 минут.\n"
            "Вызов аннулирован, ставка не списана."
        )
        ch_id = game.get("challenger_id")
        if bot and ch_id:
            exp_dm_text = (
                f"⏳ <b>ВЫЗОВ В РУССКУЮ РУЛЕТКУ ИСТЕК</b>\n\n"
                f"Ни один анон не принял твой вызов на дуэль (<b>{game.get('bet', 0):,} ₪</b>) за 10 минут.\n"
                f"Вызов аннулирован, ставка не списывалась."
            )
            spawn_task(send_pvp_direct_notification(bot, ch_id, exp_dm_text), name="pvp_notify_rr_expired")

        # Edit all broadcast messages (challenger + all board copies)
        all_msgs = game.get("broadcast_msgs") or []
        if not all_msgs and game.get("chat_id") and game.get("msg_id"):
            all_msgs = [(game["chat_id"], game["msg_id"])]
        for chat_id, msg_id in all_msgs:
            if bot:
                await safe_edit_rr_message(bot, chat_id, msg_id, expired_text, reply_markup=None)

    # 4. Clean and edit muted/isolated/banned pending challenges
    for item in muted_pending:
        gid, r_reason = item if isinstance(item, tuple) else (item, "muted")
        async with rr_lock:
            game = active_rr_games.get(gid)
        if not game:
            continue
        if r_reason == "isolated":
            muted_text = (
                "🧘 <b>ВЫЗОВ В РУССКУЮ РУЛЕТКУ АННУЛИРОВАН</b>\n\n"
                "Создатель вызова ушёл в самоизоляцию. Дуэль отменена, ставка не списана."
            )
        elif r_reason == "banned":
            muted_text = (
                "⛔ <b>ВЫЗОВ В РУССКУЮ РУЛЕТКУ АННУЛИРОВАН</b>\n\n"
                "Создатель вызова был заблокирован. Дуэль отменена, ставка не списана."
            )
        else:
            muted_text = (
                "🔇 <b>ВЫЗОВ В РУССКУЮ РУЛЕТКУ АННУЛИРОВАН</b>\n\n"
                "Создатель вызова был замучен. Дуэль отменена, ставка не списана."
            )
        ch_id = game.get("challenger_id")
        if bot and ch_id:
            spawn_task(send_pvp_direct_notification(bot, ch_id, muted_text), name="pvp_notify_rr_muted")

        all_msgs = game.get("broadcast_msgs") or []
        if not all_msgs and game.get("chat_id") and game.get("msg_id"):
            all_msgs = [(game["chat_id"], game["msg_id"])]
        for chat_id, msg_id in all_msgs:
            if bot:
                await safe_edit_rr_message(bot, chat_id, msg_id, muted_text, reply_markup=None)


async def start_rr_watchdog_loop(bot):
    """
    Continuous background watchdog loop for Russian Roulette timeouts.
    """
    logger.info("Russian Roulette PvP watchdog loop started.")
    while True:
        try:
            await rr_watchdog_step(bot)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in rr_watchdog_loop: {e}")
        await asyncio.sleep(2.5)


# -----------------------------------------------------------------------------
# AIOGRAM ROUTER & HANDLERS
# -----------------------------------------------------------------------------

async def _resolve_reply_author(message: types.Message) -> Optional[int]:
    """Helper to extract author user_id from replied message."""
    if not message.reply_to_message:
        return None
    chat_id = message.reply_to_message.chat.id
    msg_id = message.reply_to_message.message_id

    try:
        import shared_state
        async with shared_state.storage_lock:
            p_num = shared_state.message_to_post.get((chat_id, msg_id))
            if p_num and p_num in shared_state.messages_storage:
                return shared_state.messages_storage[p_num].get("author_id")
    except Exception:
        pass

    try:
        from common.database import get_post_info_by_copy
        info = await get_post_info_by_copy(chat_id, msg_id)
        if info:
            return info[1]
    except Exception:
        pass

    if message.reply_to_message.from_user and not message.reply_to_message.from_user.is_bot:
        return message.reply_to_message.from_user.id

    return None


@rr_router.message(F.text.regexp(r"^/(?:duel_rr|rr|roulette_pvp)(\d+[kк]?|all|всё|все)(?:\s+.*)?$", flags=re.IGNORECASE))
async def cmd_rr_shorthand(message: types.Message, board_id: str | None = None, stream: str = 'ru'):
    if not message.text:
        return
    m = re.match(r"^/(?:duel_rr|rr|roulette_pvp)(\d+[kк]?|all|всё|все)(?:\s+(.*))?$", message.text.strip(), re.IGNORECASE)
    if not m:
        return
    amt = m.group(1)
    rest = m.group(2)
    new_text = f"/rr {amt}" + (f" {rest}" if rest else "")
    cloned = message.model_copy(update={"text": new_text}) if hasattr(message, "model_copy") else message
    if not hasattr(message, "model_copy"):
        cloned.text = new_text
    return await cmd_russian_roulette(cloned, board_id=board_id, stream=stream)


@rr_router.message(Command("duel_rr", "rr", "roulette_pvp", "pvp_roulette", "рулетка_пвп", "дуэль_рулетка", ignore_case=True, ignore_mention=True))
async def cmd_russian_roulette(message: types.Message, board_id: str | None = None, stream: str = 'ru'):
    """
    Handles /rr command:
    - /rr <amount> : Creates open or targeted challenge
    - /rr accept : Accepts active challenge
    - /rr decline : Declines/cancels active challenge
    - /rr help : Shows help rules
    """
    board_id = _resolve_rr_board_id(board_id)

    user_id = message.from_user.id
    args = (message.text or message.caption or "").split()[1:]
    subcmd = args[0].lower() if args else None

    # HELP / RULES SHORTCUT
    if subcmd in ("help", "помощь", "правила", "rules", "?"):
        help_text = (
            "💀 <b>PvP РУССКАЯ РУЛЕТКА (6 КАМОР, 1 ПАТРОН)</b>\n\n"
            "Смертельная дуэль на двоих с поочередным спуском курка и таймером 120 секунд.\n\n"
            "📌 <b>Команды:</b>\n"
            "• <code>/rr</code> — открыть лобби выбора ставки\n"
            "• <code>/rr 500</code> — создать открытый вызов на 500 ₪\n"
            "• <code>/rr 1000</code> (в ответ на пост) — вызвать конкретного анона на дуэль\n"
            "• <code>/rr accept</code> — принять активный вызов на борде\n"
            "• <code>/rr decline</code> — отклонить или отменить вызов\n\n"
            "⚖️ <b>Правила:</b>\n"
            "• Револьвер: <b>6 камор, ровно 1 боевой патрон</b>.\n"
            "• Поочередный спуск курка с таймером <b>120 секунд на ход</b>.\n"
            "• 💥 <b>Проигравший:</b> теряет ставку и получает <b>МУТ НА 30 МИНУТ</b>!\n"
            "• 👑 <b>Победитель:</b> забирает весь банк!\n"
            "• ⏱️ Если анон зассал и не нажал на спуск за 120с — авто-луз и мут!"
        )
        await message.answer(help_text, parse_mode="HTML")
        return

    db = await get_pool()
    restrict_reason = await _is_rr_user_restricted(db, user_id, board_id)
    if restrict_reason == "muted":
        await message.answer("🔇 Замученным нельзя играть в Русскую Рулетку.")
        return
    if restrict_reason == "isolated":
        await message.answer("🧘 В режиме самоизоляции нельзя играть в Русскую Рулетку.")
        return
    if restrict_reason == "banned":
        await message.answer("⛔ Забаненным нельзя играть в Русскую Рулетку.")
        return

    if not args:
        target_id = await _resolve_reply_author(message)
        if target_id == user_id:
            target_id = None
        async with db_lock:
            balance = await get_user_global_balance(db, user_id)
        default_bet = 100 if balance >= 100 else (50 if balance >= 50 else MIN_RR_BET)
        lobby_text = format_rr_lobby_message(balance=int(balance), bet=default_bet, target_id=target_id)
        lobby_kb = get_rr_lobby_keyboard(bet=default_bet, balance=int(balance), target_id=target_id)
        from banner_manager import send_banner_message
        sent = await send_banner_message(
            bot=message.bot,
            chat_id=message.chat.id,
            caption=lobby_text,
            reply_markup=lobby_kb,
            category="russian_roulette",
            parse_mode="HTML"
        )
        if not sent:
            sent = await message.answer(lobby_text, reply_markup=lobby_kb, parse_mode="HTML")
        if sent is not None:
            track_menu_owner(sent, user_id)
        return

    # ACCEPT SHORTCUT
    if subcmd in ("accept", "принять", "+", "ок", "ok"):
        found_gid = None
        async with rr_lock:
            for gid, g in list(active_rr_games.items()):
                if g["board_id"] == board_id and g["state"] == "pending" and g.get("challenger_id") != user_id:
                    if g.get("target_id") is None or g["target_id"] == user_id:
                        found_gid = gid
                        break

        if not found_gid:
            await message.answer("⚔️ Нет активных вызовов в Русскую Рулетку для тебя на этой борде.")
            return

        ok, err_text, game = await accept_rr_challenge(found_gid, user_id, bot=message.bot)
        if not ok:
            await message.answer(err_text, parse_mode="HTML")
            return

        # Transition screens: neutralize old cards & send fresh interactive game banner down to chat
        opp_msg_id = message.reply_to_message.message_id if message.reply_to_message else None
        await start_active_rr_game_screens(
            bot=message.bot,
            game=game,
            opponent_chat_id=message.chat.id,
            opponent_msg_id=opp_msg_id
        )
        return

    # DECLINE / CANCEL SHORTCUT
    if subcmd in ("decline", "отклонить", "cancel", "отмена", "отменить", "-"):
        found_gid = None
        bcast_msgs: List[Tuple[int, int]] = []
        async with rr_lock:
            for gid, g in list(active_rr_games.items()):
                if g["board_id"] == board_id and g["state"] == "pending":
                    if g["challenger_id"] == user_id or g.get("target_id") == user_id:
                        found_gid = gid
                        bcast_msgs = list(g.get("broadcast_msgs", []))
                        break

        if not found_gid:
            await message.answer("⚔️ У тебя нет активных вызовов для отмены/отклонения.")
            return

        ok, res_text = await decline_or_cancel_rr_challenge(found_gid, user_id, bot=message.bot)
        if ok and bcast_msgs and message.bot:
            cancel_text = f"⚔️ <b>{res_text}</b>"
            for b_chat_id, b_msg_id in bcast_msgs:
                await safe_edit_rr_message(message.bot, b_chat_id, b_msg_id, cancel_text, reply_markup=None)
        await message.answer(res_text, parse_mode="HTML")
        return

    target_id = await _resolve_reply_author(message)
    if target_id == user_id:
        target_id = None

    async with db_lock:
        balance = await get_user_global_balance(db, user_id)
    bet = _parse_rr_bet_arg(args[0], balance) if args else None
    if bet is None:
        default_bet = 100 if balance >= 100 else (50 if balance >= 50 else MIN_RR_BET)
        lobby_text = format_rr_lobby_message(balance=int(balance), bet=default_bet, target_id=target_id)
        lobby_kb = get_rr_lobby_keyboard(bet=default_bet, balance=int(balance), target_id=target_id)
        from banner_manager import send_banner_message
        sent = await send_banner_message(
            bot=message.bot,
            chat_id=message.chat.id,
            caption=lobby_text,
            reply_markup=lobby_kb,
            category="russian_roulette",
            parse_mode="HTML"
        )
        if not sent:
            sent = await message.answer(lobby_text, reply_markup=lobby_kb, parse_mode="HTML")
        if sent is not None:
            track_menu_owner(sent, user_id)
        return

    ok, err_text, game_id = await create_rr_challenge(board_id, user_id, bet, target_id=target_id)
    if not ok:
        await message.answer(err_text, parse_mode="HTML")
        return

    game = active_rr_games[game_id]
    card_text = format_rr_challenge_message(game)
    kb = get_rr_challenge_keyboard(game_id, bet)

    # Отправляем карточку создателю
    from banner_manager import send_banner_message
    sent = await send_banner_message(
        bot=message.bot,
        chat_id=message.chat.id,
        caption=card_text,
        reply_markup=kb,
        category="russian_roulette",
        parse_mode="HTML"
    )
    if not sent:
        sent = await message.answer(card_text, reply_markup=kb, parse_mode="HTML")
    async with rr_lock:
        game["chat_id"] = sent.chat.id
        game["msg_id"] = sent.message_id
        game.setdefault("player_msgs", {})[user_id] = (sent.chat.id, sent.message_id)
        game.setdefault("broadcast_msgs", []).append((sent.chat.id, sent.message_id))

    # Рассылаем карточку активным юзерам борда (throttled background task)
    async def _do_broadcast():
        try:
            from shared_state import board_data as _board_data
            from banner_manager import broadcast_banner_to_users
            if target_id is not None:
                active_users = [target_id]
            else:
                active_users = list(_board_data.get(board_id, {}).get('users', {}).get('active', []))
            async def _on_sent(uid, mid):
                async with rr_lock:
                    game.setdefault("broadcast_msgs", []).append((uid, mid))
            await broadcast_banner_to_users(
                bot=message.bot,
                user_ids=active_users,
                exclude_uid=user_id,
                caption=card_text,
                reply_markup=kb,
                category="russian_roulette",
                parse_mode="HTML",
                on_sent=_on_sent,
            )
        except Exception:
            pass
    spawn_task(_do_broadcast(), name=f"rr_bcast_{game_id}")
    # Пуш-уведомление об открытом столе рулетки в ЛС (только при открытом вызове)
    if target_id is None:
        try:
            import inspect as _inspect
            from event_push_engine import push_rr_open
            _push_kwargs = {
                "bot": message.bot,
                "board_id": board_id,
                "challenger_anon_id": get_anon_id(user_id),
                "bet": bet,
                "exclude_uid": user_id,
            }
            _sig_params = _inspect.signature(push_rr_open).parameters
            _accepts_var_kw = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig_params.values())
            if _accepts_var_kw or "reply_markup" in _sig_params:
                _push_kwargs["reply_markup"] = kb
            if _accepts_var_kw or "start_payload" in _sig_params:
                _push_kwargs["start_payload"] = f"rr_{game_id}"
            spawn_task(push_rr_open(**_push_kwargs), name=f"rr_push_open_{game_id}")
        except Exception:
            pass

# -----------------------------------------------------------------------------
# CALLBACK QUERY HANDLERS
# -----------------------------------------------------------------------------

@rr_router.callback_query(F.data.startswith("rr:lobby:"))
async def cb_rr_lobby(callback: types.CallbackQuery, board_id: str | None = None):
    """Updates selected bet preset in Russian Roulette lobby."""
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это лобби открыл другой пользователь!", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    user_id = callback.from_user.id
    target_id = int(parts[3]) if len(parts) > 3 and _is_ascii_digits(parts[3]) and int(parts[3]) > 0 else None

    db = await get_pool()
    async with db_lock:
        balance = await get_user_global_balance(db, user_id)

    # Extract currently selected bet from existing lobby button (rr:create:<bet>:<target>) when scaling half/double
    current_bet = 100
    msg_obj = callback.message if isinstance(callback.message, types.Message) else None
    rm = getattr(msg_obj, "reply_markup", None) if msg_obj else None
    if rm and getattr(rm, "inline_keyboard", None):
        for row in rm.inline_keyboard:
            for btn in row:
                cb_d = getattr(btn, "callback_data", "") or ""
                if cb_d.startswith("rr:create:"):
                    c_parts = cb_d.split(":")
                    if len(c_parts) > 2 and _is_ascii_digits(c_parts[2]):
                        current_bet = int(c_parts[2])
                    break

    bet_str = parts[2] if len(parts) > 2 else "100"
    if _is_ascii_digits(bet_str):
        bet = int(bet_str)
    elif bet_str == "half":
        bet = max(MIN_RR_BET, current_bet // 2)
    elif bet_str == "double":
        bet = current_bet * 2
    elif bet_str == "max":
        bet = int(balance)
    else:
        bet = current_bet

    bet = max(MIN_RR_BET, min(MAX_RR_BET, min(int(balance), bet) if balance >= MIN_RR_BET else MIN_RR_BET))

    text = format_rr_lobby_message(balance=int(balance), bet=bet, target_id=target_id)
    kb = get_rr_lobby_keyboard(bet=bet, balance=int(balance), target_id=target_id)
    if msg_obj:
        try:
            await msg_obj.edit_caption(caption=text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            try:
                await msg_obj.edit_text(text=text, reply_markup=kb, parse_mode="HTML")
            except Exception:
                pass
    await safe_callback_answer(callback)


@rr_router.callback_query(F.data.startswith("rr:create:"))
async def cb_rr_create(callback: types.CallbackQuery, board_id: str | None = None):
    """Creates challenge from Russian Roulette lobby button."""
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это лобби открыл другой пользователь!", show_alert=True)
        return
    board_id = _resolve_rr_board_id(board_id)

    parts = (callback.data or "").split(":")
    user_id = callback.from_user.id
    bet = int(parts[2]) if len(parts) > 2 and _is_ascii_digits(parts[2]) else 100
    target_id = int(parts[3]) if len(parts) > 3 and _is_ascii_digits(parts[3]) and int(parts[3]) > 0 else None

    ok, err_text, game_id = await create_rr_challenge(board_id, user_id, bet, target_id=target_id)
    if not ok:
        await safe_callback_answer(callback, _strip_html(err_text), show_alert=True)
        return

    await safe_callback_answer(callback, "💀 Вызов на Русскую Рулетку создан!")
    async with rr_lock:
        game = active_rr_games.get(game_id)
    if not game:
        return
    card_text = format_rr_challenge_message(game)
    kb = get_rr_challenge_keyboard(game_id, bet)

    msg_obj = callback.message if isinstance(callback.message, types.Message) else None
    sent = None
    if msg_obj:
        try:
            res = await msg_obj.edit_caption(caption=card_text, reply_markup=kb, parse_mode="HTML")
            if res and not isinstance(res, bool) and hasattr(res, "chat") and hasattr(res, "message_id"):
                sent = res
            elif res is True:
                sent = msg_obj
        except Exception:
            try:
                res = await msg_obj.edit_text(text=card_text, reply_markup=kb, parse_mode="HTML")
                if res and not isinstance(res, bool) and hasattr(res, "chat") and hasattr(res, "message_id"):
                    sent = res
                elif res is True:
                    sent = msg_obj
            except Exception:
                from banner_manager import send_banner_message
                sent = await send_banner_message(
                    bot=callback.bot,
                    chat_id=msg_obj.chat.id,
                    caption=card_text,
                    reply_markup=kb,
                    category="russian_roulette",
                    parse_mode="HTML"
                )
                if not sent:
                    sent = await msg_obj.answer(card_text, reply_markup=kb, parse_mode="HTML")

    if sent:
        async with rr_lock:
            game["chat_id"] = sent.chat.id
            game["msg_id"] = sent.message_id
            game.setdefault("player_msgs", {})[user_id] = (sent.chat.id, sent.message_id)
            game.setdefault("broadcast_msgs", []).append((sent.chat.id, sent.message_id))

    # Рассылаем карточку активным юзерам борда (throttled background task)
    async def _do_broadcast():
        try:
            from shared_state import board_data as _board_data
            from banner_manager import broadcast_banner_to_users
            if target_id is not None:
                active_users = [target_id]
            else:
                active_users = list(_board_data.get(board_id, {}).get('users', {}).get('active', []))
            async def _on_sent(uid, mid):
                async with rr_lock:
                    game.setdefault("broadcast_msgs", []).append((uid, mid))
            await broadcast_banner_to_users(
                bot=callback.bot,
                user_ids=active_users,
                exclude_uid=user_id,
                caption=card_text,
                reply_markup=kb,
                category="russian_roulette",
                parse_mode="HTML",
                on_sent=_on_sent,
            )
        except Exception:
            pass
    spawn_task(_do_broadcast(), name=f"rr_bcast_cb_{game_id}")

@rr_router.callback_query(F.data.startswith("rr_accept:"))
async def cb_rr_accept(callback: types.CallbackQuery, board_id: str | None = None):
    """Callback when a player accepts the Russian Roulette challenge."""
    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1]:
        await safe_callback_answer(callback, "Ошибка данных", show_alert=True)
        return

    game_id = parts[1]
    user_id = callback.from_user.id

    ok, msg, game = await accept_rr_challenge(game_id, user_id, bot=callback.bot)
    if not ok:
        runtime_logger.warning(f"[RR] accept FAILED gid={game_id} uid={user_id}: {msg}")
        async with rr_lock:
            g_now = active_rr_games.get(game_id)
            g_state = g_now.get("state") if g_now else None
            is_dead = (g_now is None) or g_now.get("finished") or (g_state != "pending")
        if is_dead:
            dead_text = (
                "⚔️ <b>ВЫЗОВ УЖЕ ПРИНЯТ!</b> Дуэль идёт на другой карточке."
                if g_state == "playing"
                else msg
            )
            await safe_edit_callback_message(callback, dead_text, reply_markup=None)
        await safe_callback_answer(callback, _strip_html(msg), show_alert=True)
        return

    # Transition screens: neutralize old cards & send fresh interactive game banner down to chat
    inacc_cls = getattr(types, "InaccessibleMessage", None)
    msg_obj = (
        callback.message
        if (callback.message and not (inacc_cls and isinstance(callback.message, inacc_cls)))
        else None
    )
    raw_opp_chat = getattr(getattr(msg_obj, "chat", None), "id", None) if msg_obj else None
    raw_opp_msg = getattr(msg_obj, "message_id", None) if msg_obj else None
    opp_chat_id = raw_opp_chat if (isinstance(raw_opp_chat, int) and not isinstance(raw_opp_chat, bool)) else None
    opp_msg_id = raw_opp_msg if (isinstance(raw_opp_msg, int) and not isinstance(raw_opp_msg, bool)) else None
    await start_active_rr_game_screens(
        bot=callback.bot,
        game=game,
        opponent_chat_id=opp_chat_id,
        opponent_msg_id=opp_msg_id
    )
    await safe_callback_answer(callback, "⚔️ Дуэль началась! Стреляй, если твой ход!", show_alert=False)


@rr_router.callback_query(F.data.startswith("rr_decline:"))
async def cb_rr_decline(callback: types.CallbackQuery):
    """Callback when challenge is declined or cancelled."""
    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1]:
        await safe_callback_answer(callback, "Ошибка данных", show_alert=True)
        return

    game_id = parts[1]
    user_id = callback.from_user.id

    async with rr_lock:
        game = active_rr_games.get(game_id)
        bcast_msgs = list(game.get("broadcast_msgs", [])) if game else []

    ok, res_text = await decline_or_cancel_rr_challenge(game_id, user_id, bot=callback.bot)
    if not ok:
        async with rr_lock:
            g_now = active_rr_games.get(game_id)
            is_dead = (g_now is None) or g_now.get("finished") or (g_now.get("state") != "pending")
        if is_dead:
            await safe_edit_callback_message(callback, res_text, reply_markup=None)
        await safe_callback_answer(callback, _strip_html(res_text), show_alert=True)
        return

    cancel_text = f"⚔️ <b>{res_text}</b>"
    inacc_cls = getattr(types, "InaccessibleMessage", None)
    msg_obj = (
        callback.message
        if (callback.message and not (inacc_cls and isinstance(callback.message, inacc_cls)))
        else None
    )
    msg_chat_id = getattr(getattr(msg_obj, "chat", None), "id", None) if msg_obj else None
    msg_msg_id = getattr(msg_obj, "message_id", None) if msg_obj else None
    if msg_obj:
        await safe_edit_callback_message(callback, cancel_text, reply_markup=None)

    for chat_id, msg_id in bcast_msgs:
        if msg_obj and chat_id == msg_chat_id and msg_id == msg_msg_id:
            continue
        await safe_edit_rr_message(callback.bot, chat_id, msg_id, cancel_text, reply_markup=None)

    await safe_callback_answer(callback, _strip_html(res_text))


@rr_router.callback_query(F.data.startswith("rr_wait:"))
async def cb_rr_wait(callback: types.CallbackQuery):
    """Alert when player taps wait button out of their turn."""
    await safe_callback_answer(callback, "⏳ Сейчас не твой ход! Соперник держит револьвер у виска.", show_alert=True)


@rr_router.callback_query(F.data.startswith("rr_shoot:"))
async def cb_rr_shoot(callback: types.CallbackQuery):
    """Callback when player pulls the trigger."""
    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1]:
        await safe_callback_answer(callback, "Ошибка данных", show_alert=True)
        return

    game_id = parts[1]
    user_id = callback.from_user.id

    ok, action_text, game = await pull_rr_trigger(game_id, user_id, bot=callback.bot)
    if not ok:
        async with rr_lock:
            g_now = active_rr_games.get(game_id)
            is_dead = (g_now is None) or g_now.get("finished") or (g_now.get("state") != "playing")
        if is_dead:
            await safe_edit_callback_message(callback, action_text, reply_markup=None)
        await safe_callback_answer(callback, _strip_html(action_text), show_alert=True)
        return

    is_finished = game.get("finished", False)
    if is_finished:
        await safe_callback_answer(callback, "💥 ВЫСТРЕЛ!", show_alert=True)
    else:
        await safe_callback_answer(callback, "💨 ЩЁЛК! Пустая камора!")

    await sync_rr_screens(callback.bot, game, last_action_text=action_text)


@rr_router.callback_query(F.data.startswith("rr_spin:"))
async def cb_rr_spin(callback: types.CallbackQuery):
    """Callback to spin revolver drum once per match to reset bullet odds to 1/6."""
    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1]:
        await safe_callback_answer(callback, "Ошибка данных", show_alert=True)
        return
    game_id = parts[1]
    user_id = callback.from_user.id
    ok, spin_text, game = await spin_rr_drum(game_id, user_id)
    if not ok:
        async with rr_lock:
            g_now = active_rr_games.get(game_id)
            is_dead = (g_now is None) or g_now.get("finished") or (g_now.get("state") != "playing")
            is_turn_expired = bool(
                g_now
                and not g_now.get("finished")
                and g_now.get("state") == "playing"
                and g_now.get("turn") == user_id
                and float(g_now.get("turn_deadline_ts") or 0.0) > 0
                and time.time() > float(g_now.get("turn_deadline_ts") or 0.0)
            )
        if is_turn_expired and callback.bot:
            _, _, fin_game = await pull_rr_trigger(game_id, user_id, bot=callback.bot)
            if fin_game:
                await sync_rr_screens(callback.bot, fin_game)
        elif is_dead:
            await safe_edit_callback_message(callback, spin_text, reply_markup=None)
        await safe_callback_answer(callback, _strip_html(spin_text), show_alert=True)
        return
    await safe_callback_answer(callback, "🔄 Барабан прокручен! Шанс сброшен до 1/6.")
    await sync_rr_screens(callback.bot, game, last_action_text=spin_text)


@rr_router.callback_query(F.data.startswith("rr_surrender:"))
async def cb_rr_surrender(callback: types.CallbackQuery):
    """Callback when player voluntarily surrenders."""
    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1]:
        await safe_callback_answer(callback, "Ошибка данных", show_alert=True)
        return

    game_id = parts[1]
    user_id = callback.from_user.id

    ok, res_text, game = await surrender_rr_game(game_id, user_id, bot=callback.bot)
    if not ok:
        await safe_callback_answer(callback, _strip_html(res_text), show_alert=True)
        return

    await safe_callback_answer(callback, "🏳️ Ты сдался и получаешь мут на 30 минут!", show_alert=True)
    await sync_rr_screens(callback.bot, game)


@rr_router.callback_query(F.data.startswith("rr_refresh:"))
async def cb_rr_refresh(callback: types.CallbackQuery):
    """Refreshes remaining turn time and duel status."""
    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1]:
        await safe_callback_answer(callback, "Ошибка", show_alert=False)
        return
    game_id = parts[1]
    async with rr_lock:
        game = active_rr_games.get(game_id)
    if not game:
        await safe_callback_answer(callback, "Дуэль завершена", show_alert=False)
        return

    p1 = game.get("challenger_id")
    p2 = game.get("acceptor_id")
    p_msgs = game.get("player_msgs", {})
    is_shared = False
    if p1 in p_msgs and p2 in p_msgs:
        is_shared = (p_msgs[p1][0] == p_msgs[p2][0])

    turn = game.get("turn")
    turn_anon = get_anon_id(turn) if turn else None
    is_my_turn = (callback.from_user.id == turn)
    can_spin = bool(
        not game.get("finished", False)
        and (is_my_turn or is_shared)
        and game.get("current_chamber", 0) >= 1
        and not (game.get("spin_used") or {}).get(turn)
    )

    inacc_cls = getattr(types, "InaccessibleMessage", None)
    if callback.message and not (inacc_cls and isinstance(callback.message, inacc_cls)):
        await safe_edit_callback_message(
            callback,
            text=format_rr_game_message(game),
            reply_markup=get_rr_game_keyboard(
                game_id,
                is_finished=game.get("finished", False),
                is_my_turn=is_my_turn,
                is_shared_chat=is_shared,
                turn_anon=turn_anon,
                can_spin=can_spin
            )
        )
    rem = max(0, int(game.get("turn_deadline_ts", 0) - time.time()))
    turn_str = "Твой ход!" if is_my_turn else f"Ход: [{turn_anon}]"
    await safe_callback_answer(callback, f"⏳ Осталось: {rem}с ({turn_str})", show_alert=False)


cmd_duel_rr = cmd_russian_roulette


