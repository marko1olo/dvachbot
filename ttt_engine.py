# -*- coding: utf-8 -*-
"""
ttt_engine.py — High-Performance PvP Tic-Tac-Toe on Shekels (❌⭕ Крестики-Нолики) for ТГАЧ
================================================================================================
Features:
1. Challenge creation via Reply or Open Board Lobby (/ttt <bet>, /tictactoe, /кн, /крестики).
2. Interactive 3x3 Inline Keyboard with real-time state visualization (❌, ⭕, ⬜).
3. Strict 120-second turn timeout watchdog with auto-loss and pot transfer to opponent.
4. Flexible betting (50 ₪ to player's balance) with atomic escrow upon game start.
5. Juicy authentic 2ch-style board announcements via `process_new_post` upon win/draw/timeout/forfeit.
6. Fair draw mechanics with bet refund (minus 2% Abu micro-fee).
7. Complete integration with /casino, /duel, and /help.
"""

from collections import OrderedDict
import time
import re
import math
import asyncio
import random
import logging
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, field

from aiogram import Router, F, Bot
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, CallbackQuery, InaccessibleMessage
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from common.db_pool import get_pool, db_lock, db_transaction
from common.database import (
    get_user_global_balance,
    add_user_global_balance,
    deduct_user_global_balance,
    add_to_abu_fund,
    record_user_transaction,
)
from common.anon_identity import get_anon_id
from common.bot_helpers import safe_callback_answer, check_menu_owner, track_menu_owner, get_menu_owner
from common.task_manager import spawn_task

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CANCELLED_TTT_MAX = 1000


def _strip_html(text: str) -> str:
    return _HTML_TAG_RE.sub("", str(text or ""))


def _is_ascii_digits(val: str) -> bool:
    return bool(val) and val.isascii() and val.isdigit()


def _record_cancelled_ttt(game_id: str) -> None:
    _cancelled_ttt_games[game_id] = time.time()
    _cancelled_ttt_games.move_to_end(game_id)
    while len(_cancelled_ttt_games) > _CANCELLED_TTT_MAX:
        _cancelled_ttt_games.popitem(last=False)


def _parse_ttt_bet_arg(raw: str, balance: float) -> Optional[int]:
    arg = str(raw or "").lower().strip().replace(" ", "").replace(",", ".")
    for sfx in ("₪", "шекелей", "шекеля", "шекель", "рублей", "рубля", "руб", "р", "rub", "$", "usd"):
        if arg.endswith(sfx):
            arg = arg[:-len(sfx)].strip()
            break
    if arg in ("all", "вабанк", "ва-банк", "всё", "все", "макс", "max"):
        return min(MAX_TTT_BET, int(balance))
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

# ============================================================================
# CONFIGURATION & CONSTANTS
# ============================================================================

MIN_TTT_BET = 50
MAX_TTT_BET = 1_000_000
TURN_TIMEOUT_SECONDS = 120  # 2 minutes per turn
CHALLENGE_TIMEOUT_SECONDS = 600  # 10 minutes waiting for opponent to accept

ABU_WIN_RAKE_PERCENT = 0.05  # 5% commission on total pot upon victory
ABU_DRAW_FEE_PERCENT = 0.02  # 2% fee per player upon draw

EMPTY_CELL = " "
X_SYMBOL = "X"
O_SYMBOL = "O"

EMOJI_EMPTY = "⬜"
EMOJI_X = "❌"
EMOJI_O = "⭕"

WINNING_COMBINATIONS = [
    # Rows
    (0, 1, 2),
    (3, 4, 5),
    (6, 7, 8),
    # Columns
    (0, 3, 6),
    (1, 4, 7),
    (2, 5, 8),
    # Diagonals
    (0, 4, 8),
    (2, 4, 6),
]

# 2ch/Imageboard phrase generators for announcements
TTT_WIN_PUNCHLINES = [
    "«Потренируйся на кошках, казуал ебаный.»",
    "«Шах и мат, аметисты! Деньги перекочевали к бате.»",
    "«Слишком легко. Этот сыч даже не понял, как проиграл.»",
    "«IQ 200 против IQ хлебушка. Исход был предрешен.»",
    "«Шекели карман не тянут, а проигравшему пора на завод.»",
    "«Диагональ смерти закрыта, касса зафиксирована.»",
    "«Проиграть в крестики-нолики в 2026 году — это диагноз.»",
    "«Вытри сопли и пиздуй в песочницу, омежка.»",
    "«Размотал сыча на трех клетках без регистрации и смс.»",
    "«Твой уровень аналитики — предсказывать вчерашнюю погоду.»",
    "«Задоминировал над деревенским аутистом. Легчайшие шекели.»",
    "«Линия замкнута, очко разорвано, деньги на базе.»",
    "«Это было избиение младенца на координатной сетке 3х3.»",
    "«С таким скиллом тебе только капчу в гугле кликать.»",
    "«Даже нейросеть 90-х годов сыграла бы умнее этого сыча.»",
    "«Уничтожен, деклассирован и пущен по кругу в три хода.»",
    "«Спас твои шекели от инфляции, забрав их себе в карман.»",
    "«Тактика галактического уровня разбила колхозный дефенс.»",
    "«Спасибо за донат, лошок. Батя пошел пить пиво.»",
    "«Три символа в ряд — и лузер отправляется плакать под плед.»",
    "«Учи матчасть, сынуля. Здесь играют взрослые дяди.»",
    "«Победа чистая, как слеза омежки, проебавшего баланс.»",
    "«Классический блицкриг по диагонали. Сыч даже мяукнуть не успел.»",
    "«Ты пытался думать, но перегрузил процессор и проебал.»",
    "«Очередной комнатный гроссмейстер отправлен мыть парашу.»",
    "«Твой дед в окопе и то лучше крестики чертил.»",
    "«Просто нажал три кнопки и забрал чужие карманные деньги.»",
    "«Крест поставлен не только на доске, но и на твоей карьере игрока.»",
    "«Быстро, грязно и унизительно. Всё по канонам двача.»",
    "«Скилл не пропьешь, а вот ты свои шекели только что проебал.»",
    "«Математика борды беспощадна к гуманитариям.»",
    "«Зашел, поставил крест/ноль, забрал банк. Изи пизи.»",
    "«У тебя было всего 9 клеток, и ты умудрился обосраться.»",
    "«Сычевать тебе теперь с нулевым балансом до следующего пейдея.»",
    "«Тактическое превосходство подтверждено чеком в Казну Абу.»",
    "«Такой позор даже в анонимном треде стыдно показать.»",
    "«Отрицательный рост твоего кошелька зафиксирован.»",
    "«Переигран по всем фронтам. Пшёл вон с поля боя.»",
    "«Логика вышла из чата, забрав с собой твои последние шекели.»",
    "«Этот гений думал, что клетка по центру его спасет. Наивный.»",
    "«Слил партию со свистом. Касса закрыта, анон обоссан.»",
    "«Победа на классе. Возвращайся, когда отрастишь мозг.»",
    "Очередной говноед намотан на крестик. Свободен, чучело.",
    "Выебан, обоссан и отправлен в парашу. Типичный исход для омежки.",
    "АХАХАХАХ, посмотри на этого попуща. Просрал шекели как последний лох.",
    "Как же легко опускать этих куколдов-ньюфагов.",
    "Бля, это даже не избиение младенца, это чисто избиение тупого куска говна.",
    "Даже у макаки с синдромом дауна больше IQ, чем у этого попуска.",
    "Найс слил бабки, пидораха. Иди проси у мамы на обед.",
    "Ты че, серьезно думал, что выиграешь? Земля тебе пухом, хуесос.",
    "Сосни хуйца, лузер. Просто сосни.",
    "Слит и унижен по фактам. Пиздуй в свой загон.",
    "Уничтожение биомусора прошло успешно.",
    "Ну и кто тут теперь папочка, а, хуеглот?",
    "Аплодисменты этому дебилу, он сыграл хуже, чем генератор случайных чисел.",
    "Опустили на шекели и накинули за щеку. Классика Сосача.",
    "Твое место возле параши, а не за игровым столом."
]

TTT_DRAW_PUNCHLINES = [
    "«Два аутиста 9 ходов смотрели друг на друга и скатали в ничью.»",
    "«Борьба была равна — играли два гения.»",
    "«Абу забрал 2% за аренду клеток и довольно хрюкнул.»",
    "«Никто не победил, но Абу остался в плюсе.»",
    "«Девять клеток тупости: ни победителя, ни мозгов.»",
    "«Два сыча уперлись рогами в забор и поделили ноль на ноль.»",
    "«Битва титанов специальной олимпиады закончилась пшиком.»",
    "«Заставили всю доску мусором и разошлись ни с чем.»",
    "«Великие стратеги перехитрили сами себя. Ничья, епта.»",
    "«Абу довольно потирает лапки: 2% комиссии не пахнут.»",
    "«Ничьей в 3х3 гордятся только выпускники коррекционных школ.»",
    "«Столько пота ради того, чтобы просто покормить комиссию Абу.»",
    "«Оба так боялись проиграть, что забыли, как побеждать.»",
    "«Ни рыбы, ни мяса — два омежки скатали в тухлый пат.»",
    "«Клетки кончились, фантазия тоже. Расходимся, пацаны.»",
    "«Ничейный высер вселенского масштаба на 9 ячеек.»",
    "«Суммарный IQ участников равен номеру последней пустой клетки.»",
    "«Поздравляю, вы оба одинаково бездарны!»",
    "«Два сверхразума заблокировали друг друга и потеряли шекели на комиссии.»",
    "«Боевая ничья двух инвалидов логического фронта.»",
    "«Сычевали 9 ходов, а в итоге только обогатили Казну Абу.»",
    "«Так упорно блокировали ходы, будто защищали девственность.»",
    "«Оба достойны параши за такую безыдейную игру.»",
    "«Доска заполнена до отказа, тред зевает от скуки.»",
    "«Паритет двух аутистов зафиксирован протоколом борды.»",
    "«Ни один не смог нащупать победу даже с лупой.»",
    "«Комиссия Абу списана, гордость утеряна, ничья оформлена.»",
    "«Два барана на мосту 3х3. Итог предсказуемо уныл.»",
    "«Играли на интерес, а получилось как всегда — ничья и стыд.»",
    "«Слишком много осторожности для игры на девять клеток.»",
    "«Ничья в крестиках — верный признак глубокого аутизма обоих.»",
    "«Сухой остаток: минус 2% налога и ноль удовольствия.»",
    "Два говноеда так и не смогли выяснить, кто из них тупее.",
    "Ничья. Встретились два дебила, сила равна нулю.",
    "Два куколда просто потерлись друг об друга и разошлись.",
    "Хватит долбиться в шары, блять. Ничья.",
    "Даже победителя нет, просто два опущенца потеряли время.",
    "Инвалиды играли, инвалиды ничью накатали.",
    "Оба сосут хуй, но сегодня без победителя.",
    "Два куска говна столкнулись лбами. Расходимся.",
    "Скучно, блять. Два бездаря раскатали ничью.",
    "Я щас усну от вашей тупой игры. Хорошо хоть бабки вернулись."
]

TTT_TIMEOUT_PUNCHLINES = [
    "«Уснул лицом в клавиатуру прямо во время ответственного хода.»",
    "«Не выдержал накала страстей и откинулся в астрал за 120 секунд.»",
    "«Таймер 120 секунд оказался непреодолимым препятствием для сыча.»",
    "«120 секунд тишины — и шекели испарились в чужой карман.»",
    "«Думал над ходом целых 120 секунд в игре 3х3 и в итоге обосрался.»",
    "«Слишком сложно для одноклеточного: 120 секунд пролетели, мозг не включился.»",
    "«Сыч ушел варить пельмени и забыл, что на таймере всего 120 секунд.»",
    "«Две минуты смотрел на три клетки как баран на новые ворота.»",
    "«120 секунд позора! Даже улитка успела бы тыкнуть в крестик.»",
    "«Завис намертво. Перезагрузите сыча, он сломался на 120-й секунде.»",
    "«Время вышло, шекели тю-тю. Не щёлкай клювом 120 секунд!»",
    "«Пока этот тормоз рожал ход 120 секунд, оппонент успел постареть.»",
    "«Таймаут для дауна: 120 секунд на ход в крестиках-ноликах — это перебор.»",
    "«Мамка позвала кушать борщ прямо посреди партии. Слив по таймауту!»",
    "«120 секунд медитировал на пустую клетку и познал дзен поражения.»",
    "«Просрал партию просто потому, что забыл, как дышать за 120 секунд.»",
    "«Таймер тикал, очко играло, 120 секунд кончились — техлуз в копилку.»",
    "«Пинг до мозга превысил допустимый лимит в 120 секунд.»",
    "«Легчайшая победа над спящей омежкой за 120 секунд ожидания.»",
    "«Не осилил тайм-менеджмент на 120 секунд. Шагай обратно в детсад.»",
    "«Пока сыч тупил 120 секунд, соперник уже считал профит.»",
    "«120 секунд апатии и депрессии привели к потере банка.»",
    "«АФК-аутист подарил шекели бате без единого нажатия за 120 секунд.»",
    "«Мыслительный процесс длиною в 120 секунд завершился полным крахом.»",
    "«Две минуты гипнотизировал экран и всё равно проспал дедлайн.»",
    "«120 секунд на ход — и всё равно тех-луз! Пора менять провайдера мозгов.»",
    "«Уснул в луже собственной подливы за 120 секунд до победы.»",
    "«Таймер безжалостен к тормозам: 120 секунд истекли, забирайте труп.»",
    "«Казалось бы, 9 клеток, но сычу не хватило даже 120 секунд.»",
    "«Технический нокаут лентяю, проспавшему ход на 120 секунд.»",
    "«Слился по таймеру как последний казуал. 120 секунд коту под хвост!»",
    "«120 секунд молчания в эфире. Трус признан недееспособным.»",
    "Омежка зассал и сбежал под шконку. Тайм-аут, блять.",
    "Ну и где ты, хуесос? Уснул в своей блевотине? Луз по тайм-ауту.",
    "Тайм-аут! Ссыкло покинуло чат и проебало шекели.",
    "Как же он трясется, даже на кнопку нажать боится. Опущен.",
    "Время вышло, пидораха. Твои бабки теперь не твои.",
    "Просто слит в унитаз по неявке. Типичный куколд.",
    "Алло, еблан, ты уснул там? Бабки ушли победителю.",
    "Игнорщик хуев наказан шекелем. Забирайте у него всё.",
    "Дрочил под партой и забыл про ход? Земля бетоном.",
    "АФК-даун официально попущен."
]

TTT_SURRENDER_PUNCHLINES = [
    "«Выбросил белый флаг и позорно убежал с доски.»",
    "«Осознал бесперспективность бытия и нажал F.»",
    "«Сдался без боя, подарив сопернику легчайшие шекели.»",
    "«Увидел диагональ оппонента и наложил в штаны прямо на доску.»",
    "«Капитулировал, едва почувствовав запах тактического члена во рту.»",
    "«Слишком больно для неокрепшей психики — сыч ливнул в слезах.»",
    "«Нажал 'Сдаться', чтобы спасти остатки своего разбитого эго.»",
    "«Дрогнула рука омежки — белый флаг взвился над полем боя.»",
    "«Сбежал с доски быстрее, чем батя за хлебом.»",
    "«Понял, что попал в вилку, и предпочел позорную сдачу честному мату.»",
    "«Сдался в крестиках-ноликах... Ты вообще понимаешь, насколько ты жалок?»",
    "«Самослив зафиксирован. Шекели у победителя, позор у беглеца.»",
    "«Выронил мышку из вспотевших ладошек и нажал капитуляцию.»",
    "«Так испугался чужого крестика, что нажал сдаться на втором ходу.»",
    "«Позорный лив из дуэли. Смыть это пятно уже не получится.»",
    "«Сложил полномочия гроссмейстера и уполз под плинтус.»",
    "«Сдался досрочно. Видимо, вспомнил, что утюг дома не выключил.»",
    "«Осознал глубину своего умственного дна и нажал кнопку сдачи.»",
    "«Испугался неминуемого унижения и капитулировал заранее.»",
    "«Слив засчитан, омежка. Иди поплачь в подушку.»",
    "«Белый флаг на сукне! Досрочный финиш для безвольного сыча.»",
    "«Подарил победу на блюдечке. Настоящий меценат для победителя!»",
    "«Даже доиграть смелости не хватило. Полная капитуляция духа.»",
    "«Ливнул из партии, как типичный школьник из доты.»",
    "«Сдался, признав себя абсолютным нулем перед чужим крестиком.»",
    "«Позорное бегство с поля 3х3. Тред аплодирует твоей трусости!»",
    "«Не вывез морального прессинга и нажал кнопку капитуляции.»",
    "«Сдался без сопротивления, лишь бы прекратить этот позор.»",
    "«Убежал с доски, сверкая пятками и роняя кал.»",
    "«Капитуляция оформлена по всем правилам омежьего этикета.»",
    "«Позорная сдача — лучший подарок для твоего оппонента.»",
    "«Сложил лапки и отдал банк. Ни капли чести, сплошной позор.»",
    "Официально признал себя говном и сдался. Найс.",
    "Терпила сдался. Правильно, нехуй рыпаться на батю.",
    "Поднял лапки и пустил шептуна. Сдался, кусок говна.",
    "О, а вот и белый флаг от омежки. Забирай бабки.",
    "Заплакал и ливнул. Типичный сосачер.",
    "Вышел в окно. Капитуляция засчитана.",
    "Смирился со своей участью хуесоса.",
    "Даже доиграть не осилил, слабовольный кусок дерьма.",
    "Сдаться — это как раз в твоем стиле, чмоня.",
    "Капитулировал и принял за щеку. Все по кайфу."
]


# ============================================================================
# DATA MODEL & STATE
# ============================================================================

@dataclass
class TicTacToeGame:
    game_id: str
    board_id: str
    chat_id: int
    challenger_id: int  # Player 1 (❌)
    bet: int
    opponent_id: Optional[int] = None  # Player 2 (⭕)
    target_user_id: Optional[int] = None  # Specific user challenged via Reply (if any)
    msg_id: Optional[int] = None
    grid: List[str] = field(default_factory=lambda: [EMPTY_CELL] * 9)
    current_turn: int = 0  # user_id whose turn it is
    status: str = "waiting"  # "waiting", "active", "finished"
    winner_id: Optional[int] = None
    finish_reason: Optional[str] = None  # "win", "draw", "timeout", "surrender", "cancelled"
    turn_start_time: float = 0.0
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    winning_line: Optional[Tuple[int, int, int]] = None
    timeout_task: Optional[asyncio.Task] = None
    bot_instance: Optional[Bot] = None
    player_msgs: Dict[int, Tuple[int, int]] = field(default_factory=dict)
    broadcast_msgs: List[Tuple[int, int]] = field(default_factory=list)
    last_tick_ts: float = 0.0
    rematch_used: bool = False
    rematch_in_flight: bool = False
    start_screens_sent: bool = False
    finish_quote: Optional[str] = None

    @property
    def pot(self) -> int:
        return self.bet * 2

    def is_full(self) -> bool:
        return all(cell != EMPTY_CELL for cell in self.grid)

    def get_remaining_time(self) -> int:
        if self.status != "active" or self.turn_start_time <= 0:
            return TURN_TIMEOUT_SECONDS
        elapsed = time.time() - self.turn_start_time
        return max(0, int(TURN_TIMEOUT_SECONDS - elapsed))

    def get_user_symbol(self, user_id: int) -> str:
        if user_id == self.challenger_id:
            return X_SYMBOL
        elif user_id == self.opponent_id:
            return O_SYMBOL
        return "?"

    def get_user_emoji(self, user_id: int) -> str:
        sym = self.get_user_symbol(user_id)
        if sym == X_SYMBOL:
            return EMOJI_X
        elif sym == O_SYMBOL:
            return EMOJI_O
        return "❓"

    def check_winner(self) -> Optional[Tuple[str, Tuple[int, int, int]]]:
        """Returns (winning_symbol, (idx1, idx2, idx3)) if won, else None."""
        for combo in WINNING_COMBINATIONS:
            a, b, c = combo
            if self.grid[a] != EMPTY_CELL and self.grid[a] == self.grid[b] == self.grid[c]:
                return self.grid[a], combo
        return None


# Global active sessions memory registry
active_ttt_games: Dict[str, TicTacToeGame] = {}
user_active_ttt_session: Dict[int, str] = {}  # user_id -> game_id
ttt_lock = asyncio.Lock()
_cancelled_ttt_games: "OrderedDict[str, float]" = OrderedDict()


def check_user_active_in_any_game(user_id: int, current_game_id: Optional[str] = None) -> Optional[str]:
    """
    Checks if a user is currently in any active PvP game (TTT, Dice, RR).
    Cleans up stale entries if the game was already finished or purged.
    Returns string description of the active game, or None if free.
    """
    # 1. Check Tic-Tac-Toe
    gid = user_active_ttt_session.get(user_id)
    if gid and gid != current_game_id:
        g = active_ttt_games.get(gid)
        if g and getattr(g, "status", None) in ("waiting", "active", "accepting"):
            return "в крестиках-ноликах"
        else:
            user_active_ttt_session.pop(user_id, None)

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
    except Exception as e:
        logger.debug(f"[TTT] active Dice check skipped: {e}")

    # 3. Check Russian Roulette
    try:
        from russian_roulette_pvp import user_active_rr_game, active_rr_games
        gid = user_active_rr_game.get(user_id)
        if gid:
            g = active_rr_games.get(gid)
            if g and not g.get("finished") and g.get("state") not in ("finished", "expired", "cancelled"):
                return "в русской рулетке"
            else:
                user_active_rr_game.pop(user_id, None)
    except Exception as e:
        logger.debug(f"[TTT] active RR check skipped: {e}")

    return None


# ============================================================================
# HELPER FORMATTERS & KEYBOARDS
# ============================================================================

def format_bet_amount(amount: int) -> str:
    if amount >= 1_000_000:
        if amount % 1_000_000 == 0:
            return f"{amount // 1_000_000}M ₪"
        return f"{amount / 1_000_000:.1f}M ₪"
    elif amount >= 1000:
        if amount % 1000 == 0:
            return f"{amount // 1000}k ₪"
        return f"{amount / 1000:.1f}k ₪"
    return f"{amount} ₪"


def get_adaptive_bet_presets(balance: int, current_bet: int = 100) -> List[int]:
    """Generates affordable bet presets based on player's current balance."""
    ALL_PRESETS = [50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000, 250000, 500000, 1000000]
    eff_bal = max(0, int(balance))
    if eff_bal < MIN_TTT_BET:
        return [MIN_TTT_BET]
    affordable = [p for p in ALL_PRESETS if p <= eff_bal and p <= MAX_TTT_BET]
    if not affordable:
        return [max(MIN_TTT_BET, min(eff_bal, MAX_TTT_BET))]
    if len(affordable) <= 5:
        return affordable
    indices = [0, len(affordable) // 4, len(affordable) // 2, (len(affordable) * 3) // 4, len(affordable) - 1]
    return sorted(list(set(affordable[i] for i in indices)))


def get_ttt_lobby_keyboard(bet: int, balance: int = 1000, target_user_id: int = 0) -> InlineKeyboardMarkup:
    """Lobby for configuring bet before launching challenge."""
    bet = max(MIN_TTT_BET, min(MAX_TTT_BET, bet))
    presets = get_adaptive_bet_presets(balance, bet)
    t_tag = f":{target_user_id}" if target_user_id else ":0"
    preset_row = [
        InlineKeyboardButton(text=format_bet_amount(p), callback_data=f"ttt:lobby:{p}{t_tag}")
        for p in presets
    ]
    half_bet = max(MIN_TTT_BET, bet // 2)
    double_bet = min(MAX_TTT_BET, min(int(balance), bet * 2)) if balance >= bet * 2 else bet
    max_bet = max(MIN_TTT_BET, min(MAX_TTT_BET, int(balance)))
    ctrl_row = [
        InlineKeyboardButton(text="/2", callback_data=f"ttt:lobby:{half_bet}{t_tag}"),
        InlineKeyboardButton(text="x2", callback_data=f"ttt:lobby:{double_bet}{t_tag}"),
        InlineKeyboardButton(text="💰 ВА-БАНК", callback_data=f"ttt:lobby:{max_bet}{t_tag}"),
    ]
    buttons = [
        [InlineKeyboardButton(text=f"⚔️ Бросить вызов ({format_bet_amount(bet)})", callback_data=f"ttt:create:{bet}{t_tag}")],
        preset_row,
        ctrl_row,
    ]
    if balance < MIN_TTT_BET:
        buttons.append([
            InlineKeyboardButton(text="💼 Пойти на работу (/work)", callback_data="work_hub"),
            InlineKeyboardButton(text="🎁 Ежедневный бонус (/daily)", callback_data="bonus_daily"),
        ])
    buttons.extend([
        [
            InlineKeyboardButton(text="🎲 Дуэли (/duel)", callback_data="cas:menu:duel"),
            InlineKeyboardButton(text="🔙 Меню Казино", callback_data="cas:hub"),
        ],
        [
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_ttt_challenge_keyboard(game_id: str) -> InlineKeyboardMarkup:
    """Keyboard attached to the open challenge message."""
    buttons = [
        [
            InlineKeyboardButton(text="⚔️ Принять вызов (❌⭕)", callback_data=f"ttt:join:{game_id}"),
        ],
        [
            InlineKeyboardButton(text="❌ Отменить вызов", callback_data=f"ttt:cancel:{game_id}"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_ttt_game_keyboard(game: TicTacToeGame, include_rematch: bool = True) -> InlineKeyboardMarkup:
    """Interactive 3x3 grid keyboard during game + surrender/actions."""
    buttons = []

    # 3x3 Grid
    for row in range(3):
        row_buttons = []
        for col in range(3):
            idx = row * 3 + col
            cell_val = game.grid[idx]

            if cell_val == X_SYMBOL:
                btn_text = EMOJI_X
                cb_data = f"ttt:noop:{game.game_id}:{idx}"
            elif cell_val == O_SYMBOL:
                btn_text = EMOJI_O
                cb_data = f"ttt:noop:{game.game_id}:{idx}"
            else:
                btn_text = EMOJI_EMPTY
                if game.status == "active":
                    cb_data = f"ttt:mv:{game.game_id}:{idx}"
                else:
                    cb_data = f"ttt:noop:{game.game_id}:{idx}"

            row_buttons.append(InlineKeyboardButton(text=btn_text, callback_data=cb_data))
        buttons.append(row_buttons)

    # Control row
    if game.status == "active":
        buttons.append([
            InlineKeyboardButton(text="🏳️ Сдаться", callback_data=f"ttt:ff:{game.game_id}"),
            InlineKeyboardButton(text="🔄 Обновить доску", callback_data=f"ttt:refresh:{game.game_id}")
        ])
    elif game.status == "finished":
        if include_rematch and not getattr(game, "rematch_used", False) and game.opponent_id:
            buttons.append([
                InlineKeyboardButton(
                    text=f"🔄 Реванш ({format_bet_amount(game.bet)})",
                    callback_data=f"ttt:rematch:{game.game_id}"
                )
            ])
        buttons.append([
            InlineKeyboardButton(text="🎮 Новая ставка", callback_data="cas:menu:ttt"),
            InlineKeyboardButton(text="🔙 Меню Казино", callback_data="cas:hub")
        ])
        buttons.append([
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")
        ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def render_game_text(game: TicTacToeGame) -> str:
    """Renders high-clarity HTML formatted game message."""
    anon_x = get_anon_id(game.challenger_id)
    anon_o = get_anon_id(game.opponent_id) if game.opponent_id else "Ожидание соперника..."

    if game.status == "waiting":
        target_clause = ""
        if game.target_user_id:
            target_clause = f"\n🎯 Персональный вызов для: <b>Анон [{get_anon_id(game.target_user_id)}]</b>"
        return (
            f"❌⭕ <b>КРЕСТИКИ-НОЛИКИ НА ШЕКЕЛИ</b>\n\n"
            f"💰 <b>Ставка:</b> <code>{game.bet:,} ₪</code> (Общий куш: <b>{game.pot:,} ₪</b>)\n"
            f"⚔️ <b>Создатель:</b> ❌ <b>Анон [{anon_x}]</b>{target_clause}\n\n"
            f"⏳ <i>Вызов активен 10 минут. Нажми кнопку ниже или напиши <code>/ttt accept</code>, чтобы принять бой!</i>"
        )

    rem_time = game.get_remaining_time()

    if game.status == "active":
        curr_anon = get_anon_id(game.current_turn)
        curr_emoji = game.get_user_emoji(game.current_turn)

        # Highlight urgency if low time
        time_warn = "🚨 " if rem_time <= 15 else "⏳ "

        return (
            f"❌⭕ <b>КРЕСТИКИ-НОЛИКИ НА ШЕКЕЛИ (PvP)</b>\n\n"
            f"💰 <b>Банк игры:</b> <code>{game.pot:,} ₪</code> <i>(по {game.bet:,} ₪ с каждого)</i>\n"
            f"⚔️ <b>Соперники:</b>\n"
            f"  ❌ <b>Анон [{anon_x}]</b>\n"
            f"  ⭕ <b>Анон [{anon_o}]</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{time_warn}<b>На ход: 120 сек</b> (Осталось: <code>{rem_time}с</code>)\n"
            f"👉 <b>Сейчас ходит:</b> {curr_emoji} <b>Анон [{curr_anon}]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Нажимай на свободные клетки ⬜ на клавиатуре ниже:</i>"
        )

    # Finished status
    if game.finish_reason == "win":
        winner_anon = get_anon_id(game.winner_id) if game.winner_id else "?"
        winner_emoji = game.get_user_emoji(game.winner_id) if game.winner_id else "👑"
        loser_id = game.opponent_id if game.winner_id == game.challenger_id else game.challenger_id
        loser_anon = get_anon_id(loser_id) if loser_id else "?"
        is_burn_rake = game.pot > 50000
        if is_burn_rake:
            rake = max(5, int(game.pot * 0.10))
            rake_label = f"Сожжён антиинфляционный рейк 10%: {rake:,} ₪"
        else:
            rake = max(1, int(game.pot * ABU_WIN_RAKE_PERCENT))
            rake_label = f"Рейк Абу 5%: {rake:,} ₪"
        net_win = game.pot - rake

        if not game.finish_quote:
            game.finish_quote = random.choice(TTT_WIN_PUNCHLINES).strip("«»")
        win_quote = game.finish_quote
        return (
            f"🏆 <b>ИГРА ЗАВЕРШЕНА: ПОБЕДА!</b>\n\n"
            f"👑 Победитель: {winner_emoji} <b>Анон [{winner_anon}]</b>\n"
            f"💀 Проигравший: <b>Анон [{loser_anon}]</b>\n\n"
            f"💰 Выигрыш: <code>+{net_win:,} ₪</code> <i>({rake_label})</i>\n"
            f"<i>«{win_quote}»</i>"
        )
    elif game.finish_reason == "draw":
        fee = max(1, int(game.bet * ABU_DRAW_FEE_PERCENT))
        refund = game.bet - fee
        if not game.finish_quote:
            game.finish_quote = random.choice(TTT_DRAW_PUNCHLINES).strip("«»")
        draw_quote = game.finish_quote
        return (
            f"🤝 <b>ИГРА ЗАВЕРШЕНА: БОЕВАЯ НИЧЬЯ!</b>\n\n"
            f"Ни один из гроссмейстеров не смог продавить оборону!\n"
            f"• ❌ <b>Анон [{anon_x}]</b>: возврат <code>{refund:,} ₪</code>\n"
            f"• ⭕ <b>Анон [{anon_o}]</b>: возврат <code>{refund:,} ₪</code>\n"
            f"🏛 Микрокомиссия Абу (2%): по {fee:,} ₪\n\n"
            f"<i>«{draw_quote}»</i>"
        )
    elif game.finish_reason == "timeout":
        winner_anon = get_anon_id(game.winner_id) if game.winner_id else "?"
        loser_id = game.opponent_id if game.winner_id == game.challenger_id else game.challenger_id
        loser_anon = get_anon_id(loser_id) if loser_id else "?"
        is_burn_rake = game.pot > 50000
        if is_burn_rake:
            rake = max(5, int(game.pot * 0.10))
            rake_label = f"Сожжён антиинфляционный рейк 10%: {rake:,} ₪"
        else:
            rake = max(1, int(game.pot * ABU_WIN_RAKE_PERCENT))
            rake_label = f"Рейк Абу 5%: {rake:,} ₪"
        net_win = game.pot - rake
        if not game.finish_quote:
            game.finish_quote = random.choice(TTT_TIMEOUT_PUNCHLINES).strip("«»")
        timeout_quote = game.finish_quote
        return (
            f"⏰ <b>ИГРА ЗАВЕРШЕНА: ТАЙМАУТ (120 сек)!</b>\n\n"
            f"💤 <b>Анон [{loser_anon}]</b> пропустил время хода и получает тех-луз!\n"
            f"🏆 Техническая победа: <b>Анон [{winner_anon}]</b> (<code>+{net_win:,} ₪</code>, {rake_label})\n\n"
            f"<i>«{timeout_quote}»</i>"
        )
    elif game.finish_reason == "surrender":
        winner_anon = get_anon_id(game.winner_id) if game.winner_id else "?"
        loser_id = game.opponent_id if game.winner_id == game.challenger_id else game.challenger_id
        loser_anon = get_anon_id(loser_id) if loser_id else "?"
        is_burn_rake = game.pot > 50000
        if is_burn_rake:
            rake = max(5, int(game.pot * 0.10))
            rake_label = f"Сожжён антиинфляционный рейк 10%: {rake:,} ₪"
        else:
            rake = max(1, int(game.pot * ABU_WIN_RAKE_PERCENT))
            rake_label = f"Рейк Абу 5%: {rake:,} ₪"
        net_win = game.pot - rake
        if not game.finish_quote:
            game.finish_quote = random.choice(TTT_SURRENDER_PUNCHLINES).strip("«»")
        surrender_quote = game.finish_quote
        return (
            f"🏳️ <b>ИГРА ЗАВЕРШЕНА: КАПИТУЛЯЦИЯ!</b>\n\n"
            f"<b>Анон [{loser_anon}]</b> выбросил белый флаг!\n"
            f"🏆 Победитель: <b>Анон [{winner_anon}]</b> (<code>+{net_win:,} ₪</code>, {rake_label})\n\n"
            f"<i>«{surrender_quote}»</i>"
        )
    elif game.finish_reason == "cancelled":
        return "❌ <b>Вызов в крестики-нолики был отменен создателем.</b>"

    return "❌⭕ <b>Крестики-Нолики</b>"


async def safe_edit_ttt_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None
) -> bool:
    """
    Safely edits a Telegram message: tries edit_message_text first (which satisfies
    text messages and unit test mocks), and if Telegram reports 'there is no text'
    or 'no caption', falls back to edit_message_caption for photo/video banners.
    Silently ignores 'message is not modified'.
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
        err = str(e).lower()
        if "message is not modified" in err:
            return True
        if "there is no text" in err or "message to edit has no text" in err or "no text" in err:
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
                logger.debug(f"[TTT] safe_edit caption failed for {chat_id}/{message_id}: {e2}")
            except Exception as e2:
                logger.debug(f"[TTT] safe_edit caption error for {chat_id}/{message_id}: {e2}")
        else:
            logger.debug(f"[TTT] safe_edit text failed for {chat_id}/{message_id}: {e}")
    except TelegramRetryAfter as e:
        logger.warning(f"[TTT] Flood control hit: retry after {e.retry_after}s")
    except Exception as e:
        logger.debug(f"[TTT] safe_edit unexpected error for {chat_id}/{message_id}: {e}")
    return False


async def safe_edit_callback_message(
    callback: CallbackQuery,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None
) -> bool:
    """Safely edits the message associated with a CallbackQuery."""
    if not callback or not callback.message or isinstance(callback.message, InaccessibleMessage):
        return False
    chat_id = getattr(getattr(callback.message, "chat", None), "id", None)
    message_id = getattr(callback.message, "message_id", None)
    if chat_id is None or message_id is None:
        return False
    return await safe_edit_ttt_message(
        bot=callback.bot,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        reply_markup=reply_markup
    )


async def start_active_ttt_game_screens(
    bot: Bot,
    game: TicTacToeGame,
    opponent_chat_id: Optional[int] = None,
    opponent_msg_id: Optional[int] = None
) -> None:
    """
    Transitions game to active state:
    1. Neutralizes old challenge cards for spectators: 'ВЫЗОВ ПРИНЯТ'.
    2. Neutralizes old challenge cards for both players: 'ИГРА НАЧАЛАСЬ, листайте вниз'.
    3. Sends a FRESH interactive game board banner to the bottom of the chat for BOTH players.
    4. Records new message IDs in game.player_msgs.
    """
    from banner_manager import send_banner_message

    p1 = game.challenger_id
    p2 = game.opponent_id
    if not p1 or not p2:
        return

    async with ttt_lock:
        if getattr(game, "start_screens_sent", False):
            return
        game.start_screens_sent = True

    player_msgs = getattr(game, "player_msgs", None)
    if player_msgs is None:
        game.player_msgs = {}
        player_msgs = game.player_msgs

    # Identify old message locations
    p1_old = player_msgs.get(p1) or ((game.chat_id, game.msg_id) if game.chat_id and game.msg_id else None)
    p2_old = (opponent_chat_id, opponent_msg_id) if opponent_chat_id and opponent_msg_id else player_msgs.get(p2)

    anon_x = get_anon_id(p1)
    anon_o = get_anon_id(p2)

    # 1. Neutralize broadcast messages for spectators
    if getattr(game, "broadcast_msgs", None):
        spectator_text = (
            f"❌⭕ <b>КРЕСТИКИ-НОЛИКИ: ВЫЗОВ ПРИНЯТ!</b>\n\n"
            f"Партия на <code>{game.bet:,} ₪</code> уже началась между Аноном [{anon_x}] и Аноном [{anon_o}].\n"
            f"Мест за столом больше нет."
        )
        for chat_id, msg_id in list(game.broadcast_msgs):
            if p1_old and (chat_id, msg_id) == p1_old:
                continue
            if p2_old and (chat_id, msg_id) == p2_old:
                continue
            await safe_edit_ttt_message(bot, chat_id, msg_id, spectator_text, reply_markup=None)
        game.broadcast_msgs = []

    # 2. Update players' old challenge messages so they know to look at the new message below
    player_old_text = "🎮 <b>ИГРА НАЧАЛАСЬ!</b>\n\nСвежая доска отправлена новым сообщением вниз чата ⬇️"
    if p1_old:
        await safe_edit_ttt_message(bot, p1_old[0], p1_old[1], player_old_text, reply_markup=None)
    if p2_old and p2_old != p1_old:
        await safe_edit_ttt_message(bot, p2_old[0], p2_old[1], player_old_text, reply_markup=None)

    # 3. Send new fresh banner message(s) to the bottom of the chat
    rendered_text = render_game_text(game)
    kb = get_ttt_game_keyboard(game)

    p1_chat = p1_old[0] if p1_old else (game.chat_id or p1)
    p2_chat = opponent_chat_id or (p2_old[0] if p2_old else p2)

    # If both players are in the same chat (e.g. group, even via /ttt accept without reply):
    if p1_chat and p2_chat and p1_chat == p2_chat:
        target_chat = p1_chat
        sent_msg = await send_banner_message(
            bot=bot,
            chat_id=target_chat,
            caption=rendered_text,
            reply_markup=kb,
            category="ttt",
            parse_mode="HTML"
        )
        if not sent_msg:
            try:
                sent_msg = await bot.send_message(
                    chat_id=target_chat,
                    text=rendered_text,
                    reply_markup=kb,
                    parse_mode="HTML"
                )
            except Exception:
                pass
        if sent_msg:
            player_msgs[p1] = (target_chat, sent_msg.message_id)
            player_msgs[p2] = (target_chat, sent_msg.message_id)
            game.chat_id = target_chat
            game.msg_id = sent_msg.message_id
    else:
        # Separate chats (DMs or group -> DM)
        # P1 (Challenger)
        sent_p1 = await send_banner_message(
            bot=bot,
            chat_id=p1_chat,
            caption=rendered_text,
            reply_markup=kb,
            category="ttt",
            parse_mode="HTML"
        )
        if not sent_p1:
            try:
                sent_p1 = await bot.send_message(
                    chat_id=p1_chat,
                    text=rendered_text,
                    reply_markup=kb,
                    parse_mode="HTML"
                )
            except Exception:
                pass
        if sent_p1:
            player_msgs[p1] = (p1_chat, sent_p1.message_id)

        # P2 (Opponent)
        sent_p2 = await send_banner_message(
            bot=bot,
            chat_id=p2_chat,
            caption=rendered_text,
            reply_markup=kb,
            category="ttt",
            parse_mode="HTML"
        )
        if not sent_p2:
            try:
                sent_p2 = await bot.send_message(
                    chat_id=p2_chat,
                    text=rendered_text,
                    reply_markup=kb,
                    parse_mode="HTML"
                )
            except Exception:
                pass
        if sent_p2:
            player_msgs[p2] = (p2_chat, sent_p2.message_id)


async def sync_ttt_screens(bot: Bot, game: TicTacToeGame):
    """
    Simultaneously edits active game messages for BOTH players in their personal chats,
    ensuring each player gets the updated 3x3 board and active turn status.
    Also clears buttons for third-party broadcast viewers when challenge is accepted.
    """
    if not bot or not game:
        return

    p1 = game.challenger_id
    p2 = game.opponent_id
    player_msgs = getattr(game, "player_msgs", None)
    if player_msgs is None:
        game.player_msgs = {}
        player_msgs = game.player_msgs

    # Fallback for p1
    if p1 and p1 not in player_msgs and game.chat_id and game.msg_id:
        player_msgs[p1] = (game.chat_id, game.msg_id)

    rendered_text = render_game_text(game)
    kb = get_ttt_game_keyboard(game)

    # 1. Update both active players' messages (avoiding duplicate edits if in same chat)
    updated_locations = set()
    for uid in (p1, p2):
        if not uid or uid not in player_msgs:
            continue
        loc = player_msgs[uid]
        if loc in updated_locations:
            continue
        updated_locations.add(loc)
        chat_id, msg_id = loc
        await safe_edit_ttt_message(bot, chat_id, msg_id, rendered_text, kb)

    # 2. If game started or finished, neutralize other broadcast copies
    if p2 and getattr(game, "broadcast_msgs", None):
        anon_x = get_anon_id(p1)
        anon_o = get_anon_id(p2)
        other_text = (
            f"❌⭕ <b>КРЕСТИКИ-НОЛИКИ: ВЫЗОВ ПРИНЯТ!</b>\n\n"
            f"Партия на <code>{game.bet:,} ₪</code> уже началась между Аноном [{anon_x}] и Аноном [{anon_o}].\n"
            f"Мест за столом больше нет."
        )
        remaining_bcast = []
        for chat_id, msg_id in list(game.broadcast_msgs):
            if any((chat_id, msg_id) == player_msgs.get(p) for p in (p1, p2) if p in player_msgs):
                remaining_bcast.append((chat_id, msg_id))
                continue
            await safe_edit_ttt_message(bot, chat_id, msg_id, other_text, reply_markup=None)
        game.broadcast_msgs = remaining_bcast


_ttt_open_push_ts: Dict[tuple[str, int], float] = {}
_TTT_OPEN_PUSH_COOLDOWN_SEC = 60.0
_TTT_OPEN_PUSH_MAX_KEYS = 500


def _spawn_ttt_open_push(
    bot: Any,
    board_id: str,
    challenger_id: int,
    game_id: str,
    bet: int,
    reply_markup: Any,
    game: Optional[TicTacToeGame] = None,
) -> None:
    """Schedules a throttled DM push for an open Tic-Tac-Toe lobby with inline Accept button."""
    try:
        now_m = time.monotonic()
        key = (board_id, challenger_id)
        last = _ttt_open_push_ts.get(key, 0.0)
        if last > 0 and (now_m - last) < _TTT_OPEN_PUSH_COOLDOWN_SEC:
            return
        if len(_ttt_open_push_ts) >= _TTT_OPEN_PUSH_MAX_KEYS:
            cutoff = now_m - _TTT_OPEN_PUSH_COOLDOWN_SEC
            for stale_k in [k for k, ts in _ttt_open_push_ts.items() if ts <= cutoff]:
                _ttt_open_push_ts.pop(stale_k, None)
            if len(_ttt_open_push_ts) >= _TTT_OPEN_PUSH_MAX_KEYS:
                oldest_k = min(_ttt_open_push_ts, key=_ttt_open_push_ts.get)
                _ttt_open_push_ts.pop(oldest_k, None)
        _ttt_open_push_ts[key] = now_m

        import inspect as _inspect
        import event_push_engine
        push_fn = getattr(event_push_engine, "broadcast_event_push", None) or getattr(event_push_engine, "push_event_to_board", None)
        if push_fn is None:
            return
        push_kwargs: Dict[str, Any] = {
            "bot": bot,
            "board_id": board_id,
            "event_type": "ttt_open",
            "headline": "❌⭕ ОТКРЫТЫЙ ВЫЗОВ В КРЕСТИКИ-НОЛИКИ!",
            "body_lines": [
                f"👤 Аноним <b>[{get_anon_id(challenger_id)}]</b> ждёт соперника!",
                f"💰 Ставка: <code>{bet:,} ₪</code>",
                "",
                "<i>Кто первый нажмёт — тот и соперник. Победитель забирает куш!</i>",
            ],
            "exclude_uid": challenger_id,
        }
        sig_params = _inspect.signature(push_fn).parameters
        accepts_var_kw = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
        if accepts_var_kw or "reply_markup" in sig_params:
            push_kwargs["reply_markup"] = reply_markup
        if accepts_var_kw or "start_payload" in sig_params:
            push_kwargs["start_payload"] = f"ttt_{game_id}"
        if game is not None and (accepts_var_kw or "on_sent" in sig_params):
            async def _on_push_sent(uid: int, mid: int) -> None:
                async with ttt_lock:
                    game.broadcast_msgs.append((uid, mid))
            push_kwargs["on_sent"] = _on_push_sent
        spawn_task(push_fn(**push_kwargs), name=f"ttt_push_open_{game_id}")
    except Exception:
        pass


# ============================================================================
# BOARD ANNOUNCEMENT ENGINE (process_new_post)
# ============================================================================

async def publish_ttt_board_announcement(
    bot: Bot,
    board_id: str,
    text: str,
    stream: str = "ru"
) -> None:
    """Publishes spicy 2ch-style announcement directly to the board feed."""
    try:
        from shared_state import NewPostParams
        from post_processor import process_new_post

        await process_new_post(NewPostParams(
            bot_instance=bot,
            board_id=board_id,
            user_id=0,  # 0 denotes system announcement
            content={"type": "text", "text": text, "is_system_message": True},
            reply_to_post=None,
            is_shadow_muted=False,
            stream=stream
        ))
    except Exception as e:
        logger.warning(f"⚠️ Failed to publish TTT announcement to board feed: {e}")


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


# ============================================================================
# TIMEOUT WATCHDOG (120 Seconds Turn Timer)
# ============================================================================

async def _turn_timeout_watcher(game_id: str, turn_user_id: int) -> None:
    """Asynchronous background watchdog enforcing strictly 120 seconds per turn with safe interval countdown updates."""
    try:
        # Tick in 15-second increments to avoid Telegram edit flood control
        for _ in range(TURN_TIMEOUT_SECONDS // 15):
            await asyncio.sleep(15)
            async with ttt_lock:
                game = active_ttt_games.get(game_id)
                if not game or game.status != "active" or game.current_turn != turn_user_id:
                    return
            # Dynamic live message edit for BOTH players if game is still running
            bot_to_use = game.bot_instance
            if game.get_remaining_time() > 0 and bot_to_use:
                game.last_tick_ts = time.time()
                try:
                    await sync_ttt_screens(bot_to_use, game)
                except Exception as e:
                    logger.debug(f"[TTT] _turn_timeout_watcher sync error for {game_id}: {e}")

        async with ttt_lock:
            game = active_ttt_games.get(game_id)
            if not game or game.status != "active":
                return
            # Verify that current turn did not change
            if game.current_turn != turn_user_id:
                return

            # Auto-loss triggered!
            loser_id = turn_user_id
            winner_id = game.opponent_id if loser_id == game.challenger_id else game.challenger_id

            game.status = "finished"
            game.finished_at = time.time()
            game.winner_id = winner_id
            game.finish_reason = "timeout"

            # Clean user sessions
            if user_active_ttt_session.get(game.challenger_id) == game_id:
                user_active_ttt_session.pop(game.challenger_id, None)
            if game.opponent_id and user_active_ttt_session.get(game.opponent_id) == game_id:
                user_active_ttt_session.pop(game.opponent_id, None)

        # Payout logic under db_lock + db_transaction
        db = await get_pool()
        is_burn_rake = game.pot > 50000
        if is_burn_rake:
            rake = max(5, int(game.pot * 0.10))
            rake_desc = f" (сожжён рейк 10%: -{rake:,} ₪)"
        else:
            rake = max(1, int(game.pot * ABU_WIN_RAKE_PERCENT))
            rake_desc = ""
        net_win = game.pot - rake

        async with db_lock:
            async with db_transaction(db):
                await add_user_global_balance(db, winner_id, game.board_id, net_win)
                if not is_burn_rake:
                    await add_to_abu_fund(db, rake, donor_id=winner_id, reason="Рейк с таймаута в КН")
                await record_user_transaction(
                    db, winner_id, net_win, "ttt",
                    f"Техническая победа (таймаут) в КН против [{get_anon_id(loser_id)}]{rake_desc}"
                )

        # Update message in chats for BOTH players
        if game.bot_instance:
            await sync_ttt_screens(game.bot_instance, game)

        # Post 2ch announcement to board
        winner_anon = get_anon_id(winner_id)
        loser_anon = get_anon_id(loser_id)
        punchline = random.choice(TTT_TIMEOUT_PUNCHLINES)
        announcement = (
            f"💤 <b>[КРЕСТИКИ-НОЛИКИ / ТАЙМАУТ]</b>\n"
            f"<b>Анон [{loser_anon}]</b> не справился с таймером 120 сек в битве на <b>{game.pot:,} ₪</b>!\n\n"
            f"🏆 Техническая победа присуждается <b>Анону [{winner_anon}]</b>!\n"
            f"💰 Чистый занос: <code>+{net_win:,} ₪</code> <i>(Рейк Абу: {rake:,} ₪)</i>\n\n"
            f"<i>{punchline}</i>"
        )
        if game.bot_instance:
            win_notify_text = (
                f"👑 <b>ПОБЕДА В КРЕСТИКАХ-НОЛИКАХ #{game_id}!</b>\n\n"
                f"👤 Соперник: <b>Анон [{loser_anon}]</b>\n"
                f"Соперник пропустил таймер хода (120 сек).\n"
                f"💰 Твой чистый выигрыш: <b>+{net_win:,} ₪</b> (банк {game.pot:,} ₪ за вычетом рейка {rake:,} ₪ в Казну Абу) зачислен на баланс!"
            )
            lose_notify_text = (
                f"⏱️ <b>ТАЙМАУТ В КРЕСТИКАХ-НОЛИКАХ #{game_id}</b>\n\n"
                f"👤 Соперник: <b>Анон [{winner_anon}]</b>\n"
                f"Ты не сделал ход за 120 секунд (техническое поражение).\n"
                f"💸 Списано: <b>-{game.bet:,} ₪</b>."
            )
            spawn_task(send_pvp_direct_notification(game.bot_instance, winner_id, win_notify_text), name="pvp_notify_ttt_timeout_win")
            spawn_task(send_pvp_direct_notification(game.bot_instance, loser_id, lose_notify_text), name="pvp_notify_ttt_timeout_lose")
            await publish_ttt_board_announcement(game.bot_instance, game.board_id, announcement)

    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.error(f"Error in TTT turn timeout watcher: {e}", exc_info=True)


def _reset_and_start_timer(game: TicTacToeGame) -> None:
    """Cancels old timer task and spawns a fresh 120s turn timer task."""
    if game.timeout_task and not game.timeout_task.done():
        game.timeout_task.cancel()

    game.turn_start_time = time.time()
    game.timeout_task = spawn_task(
        _turn_timeout_watcher(game.game_id, game.current_turn),
        name=f"ttt_timeout_{game.game_id}",
    )


# ============================================================================
# CORE GAME ACTIONS (CREATE, JOIN, MOVE, FORFEIT, CANCEL)
# ============================================================================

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


async def _is_ttt_user_restricted(db: Any, user_id: int, board_id: str) -> Optional[str]:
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


async def create_ttt_challenge(
    bot: Bot,
    chat_id: int,
    board_id: str,
    challenger_id: int,
    bet: int,
    target_user_id: Optional[int] = None,
    stream: str = "ru"
) -> Tuple[bool, str, Optional[TicTacToeGame]]:
    """Creates a new Tic-Tac-Toe challenge and checks balance."""
    try:
        bet_val = float(bet)
        if math.isnan(bet_val) or math.isinf(bet_val):
            return False, "❌ Некорректная сумма ставки.", None
        bet = int(bet_val)
    except (ValueError, TypeError, OverflowError):
        return False, "❌ Некорректная сумма ставки.", None

    if bet < MIN_TTT_BET:
        return False, f"❌ Минимальная ставка: {MIN_TTT_BET:,} ₪", None
    if bet > MAX_TTT_BET:
        return False, f"❌ Максимальная ставка: {MAX_TTT_BET:,} ₪", None

    db = await get_pool()
    ch_restrict = await _is_ttt_user_restricted(db, challenger_id, board_id)
    if ch_restrict == "muted":
        return False, "🔇 Замученным нельзя создавать игры в крестики-нолики.", None
    if ch_restrict == "isolated":
        return False, "🧘 В режиме самоизоляции нельзя создавать игры в крестики-нолики.", None
    if ch_restrict == "banned":
        return False, "⛔ Забаненным нельзя создавать игры в крестики-нолики.", None

    async with db_lock:
        bal = await get_user_global_balance(db, challenger_id)

    if bal < bet:
        return False, f"❌ Недостаточно шекелей! Ставка {bet:,} ₪, твой баланс: {int(bal):,} ₪.", None

    async with ttt_lock:
        busy = check_user_active_in_any_game(challenger_id)
        if busy:
            return False, f"⚠️ У тебя уже есть активная партия или вызов {busy}! Заверши её или дождись окончания.", None

        import uuid
        game_id = uuid.uuid4().hex[:10]
        game = TicTacToeGame(
            game_id=game_id,
            board_id=board_id,
            chat_id=chat_id,
            challenger_id=challenger_id,
            bet=bet,
            target_user_id=target_user_id,
            status="waiting",
            bot_instance=bot,
        )
        active_ttt_games[game_id] = game
        user_active_ttt_session[challenger_id] = game_id

    return True, "OK", game


async def accept_ttt_challenge(
    bot: Bot,
    game_id: str,
    opponent_id: int
) -> Tuple[bool, str, Optional[TicTacToeGame]]:
    """Accepts challenge, locks escrow from both players, and starts the game."""
    async with ttt_lock:
        pre_game = active_ttt_games.get(game_id)
        if not pre_game:
            if game_id in _cancelled_ttt_games:
                return False, "❌ Дуэль была отозвана создателем.", None
            return False, "❌ Вызов не найден или устарел.", None
        if pre_game.status not in ("waiting",):
            if (
                pre_game.status == "cancelled"
                or getattr(pre_game, "cancel_requested", False)
                or getattr(pre_game, "finish_reason", "") == "cancelled"
                or game_id in _cancelled_ttt_games
            ):
                return False, "❌ Дуэль была отозвана создателем.", None
            return False, "❌ Эта игра уже начата или завершена.", None
        if pre_game.challenger_id == opponent_id:
            return False, "❌ Ты не можешь принять собственный вызов!", None
        if pre_game.target_user_id and pre_game.target_user_id != opponent_id:
            return False, f"❌ Этот вызов предназначен только для Анона [{get_anon_id(pre_game.target_user_id)}]!", None
        pre_busy = check_user_active_in_any_game(opponent_id, current_game_id=game_id)
        if pre_busy:
            return False, f"⚠️ У тебя уже есть активная партия или вызов {pre_busy}! Заверши её или дождись окончания.", None

    db = await get_pool()

    async with ttt_lock:
        game = active_ttt_games.get(game_id)
        if not game:
            if game_id in _cancelled_ttt_games:
                return False, "❌ Дуэль была отозвана создателем.", None
            return False, "❌ Вызов не найден или устарел.", None
        if game.status not in ("waiting",):
            if game.status == "cancelled" or getattr(game, "cancel_requested", False) or getattr(game, "finish_reason", "") == "cancelled" or game_id in _cancelled_ttt_games:
                return False, "❌ Дуэль была отозвана создателем.", None
            return False, "❌ Эта игра уже начата или завершена.", None
        if game.challenger_id == opponent_id:
            return False, "❌ Ты не можешь принять собственный вызов!", None
        if game.target_user_id and game.target_user_id != opponent_id:
            return False, f"❌ Этот вызов предназначен только для Анона [{get_anon_id(game.target_user_id)}]!", None

        busy = check_user_active_in_any_game(opponent_id, current_game_id=game_id)
        if busy:
            return False, f"⚠️ У тебя уже есть активная партия или вызов {busy}! Заверши её или дождись окончания.", None

        # Mark state and reserve session immediately to prevent double-accept race condition
        game.status = "accepting"
        user_active_ttt_session[opponent_id] = game_id

    def _ttt_rollback():
        g = active_ttt_games.get(game_id)
        if g and g.status == "accepting":
            g.status = "waiting"
        if user_active_ttt_session.get(opponent_id) == game_id:
            user_active_ttt_session.pop(opponent_id, None)

    # Mute / isolation / ban guard: check opponent and challenger before committing escrow
    opp_restrict = await _is_ttt_user_restricted(db, opponent_id, game.board_id)
    if opp_restrict:
        async with ttt_lock:
            _ttt_rollback()
        if opp_restrict == "isolated":
            return False, "🧘 В режиме самоизоляции нельзя принимать игры в крестики-нолики.", None
        if opp_restrict == "banned":
            return False, "⛔ Забаненным нельзя принимать игры в крестики-нолики.", None
        return False, "🔇 Замученным нельзя принимать игры в крестики-нолики.", None

    ch_restrict = await _is_ttt_user_restricted(db, game.challenger_id, game.board_id)
    if ch_restrict:
        async with ttt_lock:
            was_escrowed = bool(getattr(game, "escrowed", False))
            game.status = "finished"
            game.finish_reason = "cancelled"
            game.finished_at = time.time()
            active_ttt_games.pop(game_id, None)
            if user_active_ttt_session.get(game.challenger_id) == game_id:
                user_active_ttt_session.pop(game.challenger_id, None)
            if user_active_ttt_session.get(opponent_id) == game_id:
                user_active_ttt_session.pop(opponent_id, None)
        if was_escrowed and game.bet > 0:
            async with db_lock:
                async with db_transaction(db):
                    await add_user_global_balance(db, game.challenger_id, game.board_id, game.bet)
                    await record_user_transaction(db, game.challenger_id, game.bet, "ttt", f"Возврат ставки: вызов #{game_id} аннулирован")
        if ch_restrict == "isolated":
            return False, "❌ Вызов аннулирован.", None
        if ch_restrict == "banned":
            return False, "⛔ Создатель вызова заблокирован. Вызов отменён.", None
        return False, "❌ Создатель вызова был замучен. Вызов отменён.", None

    # Escrow verification under db_lock + db_transaction (never hold ttt_lock across DB I/O)
    cancel_reason = ""
    op_bal = 0.0
    async with db_lock:
        async with db_transaction(db):
            ch_bal = await get_user_global_balance(db, game.challenger_id)
            op_bal = await get_user_global_balance(db, opponent_id)

            if ch_bal < game.bet:
                cancel_reason = "challenger_balance"
            elif op_bal < game.bet:
                cancel_reason = "opponent_balance"
            else:
                ok_ch, _ = await deduct_user_global_balance(db, game.challenger_id, game.board_id, game.bet)
                ok_op, _ = await deduct_user_global_balance(db, opponent_id, game.board_id, game.bet)

                if not (ok_ch and ok_op):
                    if ok_ch:
                        await add_user_global_balance(db, game.challenger_id, game.board_id, game.bet)
                    if ok_op:
                        await add_user_global_balance(db, opponent_id, game.board_id, game.bet)
                    cancel_reason = "deduct_failed"
                else:
                    await record_user_transaction(db, game.challenger_id, -game.bet, "ttt", f"Ставка в КН против [{get_anon_id(opponent_id)}]")
                    await record_user_transaction(db, opponent_id, -game.bet, "ttt", f"Ставка в КН против [{get_anon_id(game.challenger_id)}]")

    if cancel_reason:
        async with ttt_lock:
            if cancel_reason == "challenger_balance":
                game.status = "finished"
                game.finish_reason = "cancelled"
                game.finished_at = time.time()
                active_ttt_games.pop(game_id, None)
                if user_active_ttt_session.get(game.challenger_id) == game_id:
                    user_active_ttt_session.pop(game.challenger_id, None)
                if user_active_ttt_session.get(opponent_id) == game_id:
                    user_active_ttt_session.pop(opponent_id, None)
            else:
                _ttt_rollback()
        if cancel_reason == "challenger_balance":
            return False, f"❌ У создателя вызова [{get_anon_id(game.challenger_id)}] изменился баланс. Вызов отменен.", None
        if cancel_reason == "opponent_balance":
            return False, f"❌ Недостаточно шекелей. Нужно {game.bet:,} ₪, у тебя {int(op_bal):,} ₪.", None
        return False, "❌ Ошибка списания средств. Попробуй снова.", None

    # Launch Game
    need_cancel_refund = False
    async with ttt_lock:
        if game.status == "cancelled" or getattr(game, "cancel_requested", False) or getattr(game, "finish_reason", "") == "cancelled" or game_id in _cancelled_ttt_games:
            if user_active_ttt_session.get(opponent_id) == game_id:
                user_active_ttt_session.pop(opponent_id, None)
            need_cancel_refund = True
        else:
            game.opponent_id = opponent_id
            game.status = "active"
            game.current_turn = game.challenger_id  # ❌ starts first
            game.bot_instance = bot
            user_active_ttt_session[opponent_id] = game_id
            _reset_and_start_timer(game)

    if need_cancel_refund:
        async with db_lock:
            async with db_transaction(db):
                await add_user_global_balance(db, game.challenger_id, game.board_id, game.bet)
                await add_user_global_balance(db, opponent_id, game.board_id, game.bet)
                await record_user_transaction(db, game.challenger_id, game.bet, "ttt", f"Возврат ставки: вызов #{game_id} отозван создателем")
                await record_user_transaction(db, opponent_id, game.bet, "ttt", f"Возврат ставки: вызов #{game_id} отозван создателем")
        return False, "❌ Дуэль была отозвана создателем.", None

    # Dual-Channel Fanout: notify challenger in PM that challenge was accepted
    if bot and game.challenger_id:
        acc_dm = (
            f"⚔️ <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ ПРИНЯТ!</b>\n\n"
            f"Анон <b>[{get_anon_id(opponent_id)}]</b> принял твой вызов на партию (ставка <code>{game.bet:,} ₪</code>)!\n"
            f"Твой первый ход крестиками."
        )
        spawn_task(send_pvp_direct_notification(bot, game.challenger_id, acc_dm), name="pvp_notify_ttt_accepted")

    return True, "OK", game


async def process_ttt_move(
    bot: Bot,
    game_id: str,
    user_id: int,
    cell_idx: int
) -> Tuple[bool, str, Optional[TicTacToeGame]]:
    """Handles cell click, updates grid, checks win/draw conditions."""
    if not (0 <= cell_idx < 9):
        return False, "❌ Некорректная клетка.", None

    async with ttt_lock:
        game = active_ttt_games.get(game_id)
        if not game:
            return False, "❌ Игра не найдена.", None
        if game.status != "active":
            return False, "❌ Игра уже завершена.", None
        if user_id not in (game.challenger_id, game.opponent_id):
            return False, "👀 Ты зритель в этой партии!", None
        if user_id != game.current_turn:
            return False, "⏳ Сейчас не твой ход! Подожди соперника.", None
        if game.grid[cell_idx] != EMPTY_CELL:
            return False, "⚠️ Эта клетка уже занята!", None

        # Apply move
        symbol = game.get_user_symbol(user_id)
        game.grid[cell_idx] = symbol

        # Check win
        win_result = game.check_winner()
        if win_result:
            winning_sym, combo = win_result
            game.status = "finished"
            game.finished_at = time.time()
            game.winner_id = user_id
            game.winning_line = combo
            game.finish_reason = "win"
            if game.timeout_task and not game.timeout_task.done():
                game.timeout_task.cancel()

            if user_active_ttt_session.get(game.challenger_id) == game_id:
                user_active_ttt_session.pop(game.challenger_id, None)
            if game.opponent_id and user_active_ttt_session.get(game.opponent_id) == game_id:
                user_active_ttt_session.pop(game.opponent_id, None)

            is_win = True
            is_draw = False

        elif game.is_full():
            # Draw
            game.status = "finished"
            game.finished_at = time.time()
            game.finish_reason = "draw"
            if game.timeout_task and not game.timeout_task.done():
                game.timeout_task.cancel()

            if user_active_ttt_session.get(game.challenger_id) == game_id:
                user_active_ttt_session.pop(game.challenger_id, None)
            if game.opponent_id and user_active_ttt_session.get(game.opponent_id) == game_id:
                user_active_ttt_session.pop(game.opponent_id, None)

            is_win = False
            is_draw = True
        else:
            # Switch turn
            is_win = False
            is_draw = False
            game.current_turn = game.opponent_id if user_id == game.challenger_id else game.challenger_id
            _reset_and_start_timer(game)

    # Handle financial settlement outside ttt_lock
    if is_win or is_draw:
        return await finish_ttt_game(game, is_win=is_win, is_draw=is_draw, bot=bot)

    return True, "OK", game


async def finish_ttt_game(
    game: TicTacToeGame,
    is_win: bool = False,
    is_draw: bool = False,
    bot: Optional[Bot] = None
) -> Tuple[bool, str, Optional[TicTacToeGame]]:
    """Handles financial settlement, broadcast announcements, and private DMs for finished TTT game."""
    db = await get_pool()
    if is_win:
        is_burn_rake = game.pot > 50000
        if is_burn_rake:
            rake = max(5, int(game.pot * 0.10))
            rake_desc = f" (сожжён рейк 10%: -{rake:,} ₪)"
        else:
            rake = max(1, int(game.pot * ABU_WIN_RAKE_PERCENT))
            rake_desc = ""

        net_win = game.pot - rake
        loser_id = game.opponent_id if game.winner_id == game.challenger_id else game.challenger_id

        async with db_lock:
            async with db_transaction(db):
                await add_user_global_balance(db, game.winner_id, game.board_id, net_win)
                if not is_burn_rake:
                    await add_to_abu_fund(db, rake, donor_id=game.winner_id, reason="Рейк с победы в КН")
                await record_user_transaction(
                    db, game.winner_id, net_win, "ttt",
                    f"Победа в КН против [{get_anon_id(loser_id)}]{rake_desc}"
                )

        # 2ch board announcement
        winner_anon = get_anon_id(game.winner_id)
        loser_anon = get_anon_id(loser_id)
        winner_emoji = game.get_user_emoji(game.winner_id)
        punchline = random.choice(TTT_WIN_PUNCHLINES)
        announcement = (
            f"🎮 <b>[КРЕСТИКИ-НОЛИКИ / ПОБЕДА]</b>\n"
            f"Ебанаты сыграли в крестики-нолики на <b>{game.pot:,} ₪</b>!\n\n"
            f"🏆 <b>Анон [{winner_anon}]</b> ({winner_emoji}) раскатал по доске сыча <b>Анона [{loser_anon}]</b>!\n"
            f"💰 Занос: <code>+{net_win:,} ₪</code> <i>(Рейк Абу: {rake:,} ₪)</i>\n\n"
            f"<i>{punchline}</i>"
        )
        bot_to_use = bot or game.bot_instance
        if bot_to_use:
            loser_anon = get_anon_id(loser_id)
            winner_anon = get_anon_id(game.winner_id)
            win_notify_text = (
                f"👑 <b>ПОБЕДА В КРЕСТИКАХ-НОЛИКАХ #{game.game_id}!</b>\n\n"
                f"👤 Соперник: <b>Анон [{loser_anon}]</b>\n"
                f"Ты собрал выигрышную линию!\n"
                f"💰 Твой чистый выигрыш: <b>+{net_win:,} ₪</b> (банк {game.pot:,} ₪ за вычетом рейка {rake:,} ₪ в Казну Абу) зачислен на баланс!\n\n"
                f"<i>Зачётная партия? Кинуть сопернику на чай реплаем на его пост: <code>/pay &lt;сумма&gt;</code></i>"
            )
            lose_notify_text = (
                f"💀 <b>ПОРАЖЕНИЕ В КРЕСТИКАХ-НОЛИКАХ #{game.game_id}</b>\n\n"
                f"👤 Соперник: <b>Анон [{winner_anon}]</b>\n"
                f"Соперник собрал выигрышную линию.\n"
                f"💸 Списано: <b>-{game.bet:,} ₪</b>."
            )
            spawn_task(send_pvp_direct_notification(bot_to_use, game.winner_id, win_notify_text), name="pvp_notify_ttt_win")
            spawn_task(send_pvp_direct_notification(bot_to_use, loser_id, lose_notify_text), name="pvp_notify_ttt_lose")
            await publish_ttt_board_announcement(bot_to_use, game.board_id, announcement)

    elif is_draw:
        fee = max(1, int(game.bet * ABU_DRAW_FEE_PERCENT))
        refund = game.bet - fee

        async with db_lock:
            async with db_transaction(db):
                await add_user_global_balance(db, game.challenger_id, game.board_id, refund)
                await add_user_global_balance(db, game.opponent_id, game.board_id, refund)
                await add_to_abu_fund(db, fee * 2, donor_id=game.challenger_id, reason="Микрокомиссия 2% за ничью в КН")
                await record_user_transaction(db, game.challenger_id, refund, "ttt", "Возврат ставки (ничья КН)")
                await record_user_transaction(db, game.opponent_id, refund, "ttt", "Возврат ставки (ничья КН)")

        # 2ch board announcement
        anon_x = get_anon_id(game.challenger_id)
        anon_o = get_anon_id(game.opponent_id)
        punchline = random.choice(TTT_DRAW_PUNCHLINES)
        announcement = (
            f"🤝 <b>[КРЕСТИКИ-НОЛИКИ / НИЧЬЯ]</b>\n"
            f"Два сверхразума <b>Анон [{anon_x}]</b> и <b>Анон [{anon_o}]</b> скатали в ничью на <b>{game.pot:,} ₪</b>!\n\n"
            f"Ставки возвращены владельцам (минус 2% налог Абу: по {fee:,} ₪).\n\n"
            f"<i>{punchline}</i>"
        )
        bot_to_use = bot or game.bot_instance
        if bot_to_use:
            draw_notify_text_x = (
                f"🤝 <b>НИЧЬЯ В КРЕСТИКАХ-НОЛИКАХ #{game.game_id}</b>\n\n"
                f"👤 Соперник: <b>Анон [{anon_o}]</b>\n"
                f"Все 9 клеток заняты, ничья!\n"
                f"💰 Твоя ставка возвращена: <b>+{refund:,} ₪</b> (за вычетом 2% в Казну Абу)."
            )
            draw_notify_text_o = (
                f"🤝 <b>НИЧЬЯ В КРЕСТИКАХ-НОЛИКАХ #{game.game_id}</b>\n\n"
                f"👤 Соперник: <b>Анон [{anon_x}]</b>\n"
                f"Все 9 клеток заняты, ничья!\n"
                f"💰 Твоя ставка возвращена: <b>+{refund:,} ₪</b> (за вычетом 2% в Казну Абу)."
            )
            spawn_task(send_pvp_direct_notification(bot_to_use, game.challenger_id, draw_notify_text_x), name="pvp_notify_ttt_draw_x")
            spawn_task(send_pvp_direct_notification(bot_to_use, game.opponent_id, draw_notify_text_o), name="pvp_notify_ttt_draw_o")
            await publish_ttt_board_announcement(bot_to_use, game.board_id, announcement)

    return True, "OK", game


async def surrender_ttt_game(
    bot: Bot,
    game_id: str,
    user_id: int
) -> Tuple[bool, str, Optional[TicTacToeGame]]:
    """Handles surrender button click."""
    async with ttt_lock:
        game = active_ttt_games.get(game_id)
        if not game:
            return False, "❌ Игра не найдена.", None
        if game.status != "active":
            return False, "❌ Игра не активна.", None
        if user_id not in (game.challenger_id, game.opponent_id):
            return False, "👀 Ты не участник этой партии!", None

        loser_id = user_id
        winner_id = game.opponent_id if loser_id == game.challenger_id else game.challenger_id

        game.status = "finished"
        game.finished_at = time.time()
        game.winner_id = winner_id
        game.finish_reason = "surrender"
        if game.timeout_task and not game.timeout_task.done():
            game.timeout_task.cancel()

        if user_active_ttt_session.get(game.challenger_id) == game_id:
            user_active_ttt_session.pop(game.challenger_id, None)
        if game.opponent_id and user_active_ttt_session.get(game.opponent_id) == game_id:
            user_active_ttt_session.pop(game.opponent_id, None)

    # Financial settlement
    db = await get_pool()
    is_burn_rake = game.pot > 50000
    if is_burn_rake:
        rake = max(5, int(game.pot * 0.10))
        rake_desc = f" (сожжён рейк 10%: -{rake:,} ₪)"
    else:
        rake = max(1, int(game.pot * ABU_WIN_RAKE_PERCENT))
        rake_desc = ""
    net_win = game.pot - rake

    async with db_lock:
        async with db_transaction(db):
            await add_user_global_balance(db, winner_id, game.board_id, net_win)
            if not is_burn_rake:
                await add_to_abu_fund(db, rake, donor_id=winner_id, reason="Рейк при сдаче в КН")
            await record_user_transaction(db, winner_id, net_win, "ttt", f"Победа (сдача) в КН против [{get_anon_id(loser_id)}]{rake_desc}")

    # 2ch announcement
    winner_anon = get_anon_id(winner_id)
    loser_anon = get_anon_id(loser_id)
    punchline = random.choice(TTT_SURRENDER_PUNCHLINES)
    announcement = (
        f"🏳️ <b>[КРЕСТИКИ-НОЛИКИ / СДАЧА]</b>\n"
        f"<b>Анон [{loser_anon}]</b> выбросил белый флаг в дуэли на <b>{game.pot:,} ₪</b>!\n\n"
        f"🏆 <b>Анон [{winner_anon}]</b> забирает куш <code>+{net_win:,} ₪</code> без боя!\n\n"
        f"<i>{punchline}</i>"
    )
    bot_to_use = bot or game.bot_instance
    if bot_to_use:
        win_notify_text = (
            f"👑 <b>ПОБЕДА В КРЕСТИКАХ-НОЛИКАХ #{game_id}!</b>\n\n"
            f"👤 Соперник: <b>Анон [{loser_anon}]</b>\n"
            f"Соперник сдался без боя!\n"
            f"💰 Твой чистый выигрыш: <b>+{net_win:,} ₪</b> зачислен на баланс!"
        )
        lose_notify_text = (
            f"🏳️ <b>КАПИТУЛЯЦИЯ В КРЕСТИКАХ-НОЛИКАХ #{game_id}</b>\n\n"
            f"👤 Соперник: <b>Анон [{winner_anon}]</b>\n"
            f"Ты сдался.\n"
            f"💸 Списано: <b>-{game.bet:,} ₪</b>."
        )
        spawn_task(send_pvp_direct_notification(bot_to_use, winner_id, win_notify_text), name="pvp_notify_ttt_ff_win")
        spawn_task(send_pvp_direct_notification(bot_to_use, loser_id, lose_notify_text), name="pvp_notify_ttt_ff_lose")
        await publish_ttt_board_announcement(bot_to_use, game.board_id, announcement)

    return True, "OK", game


async def cancel_ttt_challenge(
    game_id: str,
    user_id: int,
    bot: Optional[Bot] = None
) -> Tuple[bool, str]:
    """Cancels a pending challenge before anyone joins (by creator or target)."""
    async with ttt_lock:
        game = active_ttt_games.get(game_id)
        if not game:
            if user_active_ttt_session.get(user_id) == game_id:
                user_active_ttt_session.pop(user_id, None)
            return False, "❌ Вызов не найден или уже завершен."
        is_creator = (game.challenger_id == user_id)
        is_target = (game.target_user_id and game.target_user_id == user_id)
        if not is_creator and not is_target:
            return False, "❌ Только участники вызова могут его отменить!"

        ch_id = game.challenger_id
        tgt_id = game.target_user_id

        if game.status != "waiting":
            if game.status == "accepting" and is_creator:
                # Creator cancelled while opponent is in flight!
                _record_cancelled_ttt(game_id)
                game.status = "finished"
                game.finish_reason = "cancelled"
                game.cancel_requested = True
                game.finished_at = time.time()
                active_ttt_games.pop(game_id, None)
                if user_active_ttt_session.get(ch_id) == game_id:
                    user_active_ttt_session.pop(ch_id, None)
                if tgt_id and user_active_ttt_session.get(tgt_id) == game_id:
                    user_active_ttt_session.pop(tgt_id, None)
                return True, "✅ Вызов успешно отменен."
            return False, "❌ Нельзя отменить уже начатую игру!"

        _record_cancelled_ttt(game_id)
        game.status = "finished"
        game.finish_reason = "cancelled"
        game.finished_at = time.time()
        active_ttt_games.pop(game_id, None)
        if user_active_ttt_session.get(ch_id) == game_id:
            user_active_ttt_session.pop(ch_id, None)
        if tgt_id and user_active_ttt_session.get(tgt_id) == game_id:
            user_active_ttt_session.pop(tgt_id, None)

        if is_creator:
            return True, "✅ Вызов успешно отменен."
        else:
            if bot and ch_id:
                dec_dm = (
                    f"⚔️ <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ ОТКЛОНЕН</b>\n\n"
                    f"Анон [{get_anon_id(user_id)}] отклонил твой вызов на партию."
                )
                spawn_task(send_pvp_direct_notification(bot, ch_id, dec_dm), name="pvp_notify_ttt_declined")
            return True, f"❌ Вызов на партию отклонен Аноном [{get_anon_id(user_id)}]."


# ============================================================================
# AIOGRAM ROUTER & HANDLERS
# ============================================================================

router = Router(name="ttt_engine")


@router.message(F.text.regexp(r"^/(?:ttt|tictactoe|кн|крестики)(\d+[kк]?|all|всё|все)(?:\s+.*)?$", flags=re.IGNORECASE))
async def cmd_ttt_shorthand(message: Message, board_id: Optional[str] = None, stream: str = "ru"):
    if not message.text:
        return
    m = re.match(r"^/(?:ttt|tictactoe|кн|крестики)(\d+[kк]?|all|всё|все)(?:\s+(.*))?$", message.text.strip(), re.IGNORECASE)
    if not m:
        return
    amt = m.group(1)
    rest = m.group(2)
    new_text = f"/ttt {amt}" + (f" {rest}" if rest else "")
    cloned = message.model_copy(update={"text": new_text}) if hasattr(message, "model_copy") else message
    if not hasattr(message, "model_copy"):
        cloned.text = new_text
    return await cmd_ttt(cloned, board_id=board_id, stream=stream)


@router.message(Command("ttt", "tictactoe", "кн", "крестики", "крестикинолики", ignore_case=True, ignore_mention=True))
async def cmd_ttt(message: Message, board_id: Optional[str] = None, stream: str = "ru"):
    """Main command handler for /ttt [bet] / [accept]."""
    if not board_id:
        return
    user_id = message.from_user.id
    text = (message.text or message.caption or "").strip()
    parts = text.split()
    args = parts[1:] if len(parts) > 1 else []

    # Handle "/ttt accept"
    if args and args[0].lower() in ("accept", "принять", "+", "yes", "да"):
        # Search by reply first
        found_game_id = None
        active_game = None
        async with ttt_lock:
            if message.reply_to_message:
                reply_msg_id = message.reply_to_message.message_id
                for gid, g in list(active_ttt_games.items()):
                    if g.status == "waiting" and g.board_id == board_id:
                        if g.msg_id == reply_msg_id or any(
                            cid == message.chat.id and mid == reply_msg_id
                            for cid, mid in getattr(g, "broadcast_msgs", [])
                        ):
                            found_game_id = gid
                            break

            # If not by reply, find any open challenge on board
            if not found_game_id:
                for gid, g in list(active_ttt_games.items()):
                    if g.status == "waiting" and g.board_id == board_id and g.challenger_id != user_id:
                        if not g.target_user_id or g.target_user_id == user_id:
                            found_game_id = gid
                            break

            if not found_game_id:
                for gid, g in list(active_ttt_games.items()):
                    if g.status == "active" and (g.challenger_id == user_id or g.opponent_id == user_id):
                        active_game = g
                        break

        if not found_game_id:
            if active_game:
                whose_turn = "Твой ход! Выбирай клетку на поле ниже." if active_game.current_turn == user_id else "Ход соперника, ожидай..."
                await message.answer(
                    f"⚔️ <b>Партия уже идёт!</b> {whose_turn}\n\n" + render_game_text(active_game),
                    reply_markup=get_ttt_game_keyboard(active_game),
                    parse_mode="HTML"
                )
                return

            await message.answer("❌ Нет активных вызовов в крестики-нолики на этой борде.")
            return

        ok, err, game = await accept_ttt_challenge(message.bot, found_game_id, user_id)
        if not ok:
            await message.answer(err)
            return

        # Transition game screens: neutralize old challenge messages and send fresh banners down
        await start_active_ttt_game_screens(
            bot=message.bot,
            game=game,
            opponent_chat_id=message.chat.id,
            opponent_msg_id=message.reply_to_message.message_id if message.reply_to_message else None
        )
        return

    # Handle "/ttt cancel"
    if args and args[0].lower() in ("cancel", "отмена", "отменить"):
        gid = user_active_ttt_session.get(user_id)
        if not gid:
            await message.answer("❌ У тебя нет активных вызовов.")
            return
        async with ttt_lock:
            game = active_ttt_games.get(gid)
            broadcast_msgs = list(getattr(game, "broadcast_msgs", [])) if game else []
            is_target = bool(game and game.target_user_id and game.target_user_id == user_id)
        ok, msg = await cancel_ttt_challenge(gid, user_id, bot=message.bot)
        if ok and broadcast_msgs and message.bot:
            cancel_text = (
                f"❌ <b>Вызов в крестики-нолики отклонен Аноном [{get_anon_id(user_id)}].</b>"
                if is_target
                else "❌ <b>Вызов в крестики-нолики отменен создателем.</b>"
            )
            for b_chat_id, b_msg_id in broadcast_msgs:
                await safe_edit_ttt_message(
                    bot=message.bot,
                    chat_id=b_chat_id,
                    message_id=b_msg_id,
                    text=cancel_text,
                    reply_markup=None,
                )
        await message.answer(msg)
        return

    # Mute / isolation / ban guard: restricted users cannot accept, create, or open lobby
    db = await get_pool()
    restrict_reason = await _is_ttt_user_restricted(db, user_id, board_id)
    if restrict_reason == "muted":
        await message.answer("🔇 Замученным нельзя играть в крестики-нолики.")
        return
    if restrict_reason == "isolated":
        await message.answer("🧘 В режиме самоизоляции нельзя играть в крестики-нолики.")
        return
    if restrict_reason == "banned":
        await message.answer("⛔ Забаненным нельзя играть в крестики-нолики.")
        return

    # Target user via Reply (if any)
    target_user_id = None
    if message.reply_to_message:
        try:
            from common.bot_helpers import get_author_id_by_reply
            target_user_id = await get_author_id_by_reply(message)
        except Exception:
            target_user_id = message.reply_to_message.from_user.id if (message.reply_to_message.from_user and not message.reply_to_message.from_user.is_bot) else None
        if target_user_id == user_id or target_user_id == 0:
            target_user_id = None

    # Parse Bet or Open Lobby (supports 1k/1к/all suffixes)
    async with db_lock:
        balance = await get_user_global_balance(db, user_id)
    bet = _parse_ttt_bet_arg(args[0], balance) if args else None
    if bet is None:
        default_bet = 100 if balance >= 100 else (50 if balance >= 50 else MIN_TTT_BET)
        kb = get_ttt_lobby_keyboard(default_bet, balance=int(balance), target_user_id=target_user_id or 0)
        target_str = f"🎯 <b>Цель:</b> Анон <code>[{get_anon_id(target_user_id)}]</code>\n" if target_user_id else ""
        caption = (
            f"❌⭕ <b>КРЕСТИКИ-НОЛИКИ НА ШЕКЕЛИ (PvP)</b>\n\n"
            f"💳 Твой баланс: <code>{int(balance):,} ₪</code>\n"
            f"💰 Выбранная ставка: <code>{default_bet:,} ₪</code>\n"
            f"{target_str}\n"
            f"Правила:\n"
            f"• Поле 3x3, ходы по очереди (❌ начинают первыми).\n"
            f"• ⏳ <b>Строго 120 секунд на ход!</b> При таймауте — авто-луз и передача банка.\n"
            f"• При ничьей — возврат ставки (минус 2% сбор Абу).\n"
            f"• Победитель забирает банк (минус 5% рейк Абу).\n\n"
            f"Выбери ставку кнопками или напиши: <code>/ttt 500</code>"
        )
        from banner_manager import send_banner_message
        sent = await send_banner_message(
            bot=message.bot,
            chat_id=message.chat.id,
            caption=caption,
            reply_markup=kb,
            category="ttt",
            parse_mode="HTML"
        )
        if not sent:
            sent = await message.answer(caption, reply_markup=kb, parse_mode="HTML")
        if sent is not None:
            track_menu_owner(sent, user_id)
        return
    ok, err, game = await create_ttt_challenge(
        bot=message.bot,
        chat_id=message.chat.id,
        board_id=board_id,
        challenger_id=user_id,
        bet=bet,
        target_user_id=target_user_id,
        stream=stream
    )
    if not ok or not game:
        if "Недостаточно шекелей" in err:
            from casino_engine import get_casino_insufficient_funds_keyboard
            err_kb = get_casino_insufficient_funds_keyboard(int(balance))
        else:
            err_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="❌⭕ Открыть лобби (/ttt)", callback_data="cas:menu:ttt"),
                InlineKeyboardButton(text="🔙 Меню Казино", callback_data="cas:hub"),
            ]])
        await message.answer(err, reply_markup=err_kb, parse_mode="HTML")
        return

    kb = get_ttt_challenge_keyboard(game.game_id)
    from banner_manager import send_banner_message
    sent = await send_banner_message(
        bot=message.bot,
        chat_id=message.chat.id,
        caption=render_game_text(game),
        reply_markup=kb,
        category="ttt",
        parse_mode="HTML"
    )
    if not sent:
        sent = await message.answer(render_game_text(game), reply_markup=kb, parse_mode="HTML")
    game.msg_id = sent.message_id
    game.player_msgs[user_id] = (sent.chat.id, sent.message_id)
    game.broadcast_msgs.append((sent.chat.id, sent.message_id))

    # Рассылаем карточку активным юзерам борда (throttled background task)
    async def _do_broadcast():
        try:
            from shared_state import board_data as _board_data
            from banner_manager import broadcast_banner_to_users
            if target_user_id is not None:
                active_users = [target_user_id]
            else:
                active_users = list(_board_data.get(board_id, {}).get('users', {}).get('active', []))
            async def _on_sent(uid, mid):
                game.broadcast_msgs.append((uid, mid))
            await broadcast_banner_to_users(
                bot=message.bot,
                user_ids=active_users,
                exclude_uid=user_id,
                caption=render_game_text(game),
                reply_markup=kb,
                category="ttt",
                parse_mode="HTML",
                on_sent=_on_sent,
            )
        except Exception:
            pass
    spawn_task(_do_broadcast(), name=f"ttt_bcast_{game.game_id}")
    if target_user_id is None:
        _spawn_ttt_open_push(
            bot=message.bot,
            board_id=board_id,
            challenger_id=user_id,
            game_id=game.game_id,
            bet=bet,
            reply_markup=kb,
            game=game,
        )

    try:
        await message.delete()
    except Exception:
        pass


@router.callback_query(F.data == "cas:menu:ttt")
async def cb_casino_ttt_menu(callback: CallbackQuery, board_id: Optional[str] = None):
    """Opens Tic-Tac-Toe lobby from casino hub."""
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    user_id = callback.from_user.id
    db = await get_pool()
    async with db_lock:
        balance = await get_user_global_balance(db, user_id)

    default_bet = 100 if balance >= 100 else 50
    kb = get_ttt_lobby_keyboard(default_bet, balance=int(balance))
    caption = (
        f"❌⭕ <b>КРЕСТИКИ-НОЛИКИ НА ШЕКЕЛИ (PvP)</b>\n\n"
        f"💳 Твой баланс: <code>{int(balance):,} ₪</code>\n"
        f"💰 Выбранная ставка: <code>{default_bet:,} ₪</code>\n\n"
        f"Выбери размер ставки и создай открытый вызов на доску:"
    )
    msg_obj = callback.message if isinstance(callback.message, Message) else None
    if msg_obj:
        edited = False
        target_msg = None
        try:
            res = await msg_obj.edit_caption(caption=caption, reply_markup=kb, parse_mode="HTML")
            edited = True
            target_msg = res if (res and not isinstance(res, bool) and hasattr(res, "chat") and hasattr(res, "message_id")) else msg_obj
        except Exception:
            try:
                res = await msg_obj.edit_text(caption, reply_markup=kb, parse_mode="HTML")
                edited = True
                target_msg = res if (res and not isinstance(res, bool) and hasattr(res, "chat") and hasattr(res, "message_id")) else msg_obj
            except Exception:
                pass
        if not edited:
            from banner_manager import send_banner_message
            sent_menu = await send_banner_message(
                bot=callback.bot,
                chat_id=msg_obj.chat.id,
                caption=caption,
                reply_markup=kb,
                category="ttt",
                parse_mode="HTML"
            )
            if not sent_menu:
                sent_menu = await msg_obj.answer(caption, reply_markup=kb, parse_mode="HTML")
            target_msg = sent_menu
        if target_msg is not None and get_menu_owner(target_msg) is None:
            track_menu_owner(target_msg, user_id)
    await safe_callback_answer(callback)


@router.callback_query(F.data.startswith("ttt:lobby:"))
async def cb_ttt_lobby_change_bet(callback: CallbackQuery):
    """Updates selected bet preset in lobby."""
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это лобби открыл другой пользователь!", show_alert=True)
        return
    user_id = callback.from_user.id
    parts = (callback.data or "").split(":")
    bet = int(parts[2]) if len(parts) > 2 and _is_ascii_digits(parts[2]) else 100
    target_user_id = int(parts[3]) if len(parts) > 3 and _is_ascii_digits(parts[3]) and int(parts[3]) > 0 else 0

    db = await get_pool()
    async with db_lock:
        balance = await get_user_global_balance(db, user_id)

    bet = max(MIN_TTT_BET, min(MAX_TTT_BET, min(int(balance), bet) if balance >= MIN_TTT_BET else MIN_TTT_BET))
    kb = get_ttt_lobby_keyboard(bet, balance=int(balance), target_user_id=target_user_id)
    target_str = f"🎯 <b>Цель:</b> Анон <code>[{get_anon_id(target_user_id)}]</code>\n" if target_user_id else ""
    caption = (
        f"❌⭕ <b>КРЕСТИКИ-НОЛИКИ НА ШЕКЕЛИ (PvP)</b>\n\n"
        f"💳 Твой баланс: <code>{int(balance):,} ₪</code>\n"
        f"💰 Выбранная ставка: <code>{bet:,} ₪</code>\n"
        f"{target_str}\n"
        f"Выбери размер ставки и создай вызов на доску:"
    )
    msg_obj = callback.message if isinstance(callback.message, Message) else None
    if msg_obj:
        try:
            await msg_obj.edit_caption(caption=caption, reply_markup=kb, parse_mode="HTML")
        except Exception:
            try:
                await msg_obj.edit_text(caption, reply_markup=kb, parse_mode="HTML")
            except Exception:
                pass
    await safe_callback_answer(callback)


@router.callback_query(F.data.startswith("ttt:create:"))
async def cb_ttt_create(callback: CallbackQuery, board_id: Optional[str] = None):
    """Creates challenge from lobby button."""
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это лобби открыл другой пользователь!", show_alert=True)
        return
    if not board_id:
        board_id = "b"
    user_id = callback.from_user.id
    parts = (callback.data or "").split(":")
    bet = int(parts[2]) if len(parts) > 2 and _is_ascii_digits(parts[2]) else 100
    target_user_id = int(parts[3]) if len(parts) > 3 and _is_ascii_digits(parts[3]) and int(parts[3]) > 0 else None

    msg_obj = callback.message if isinstance(callback.message, Message) else None
    if not msg_obj:
        await safe_callback_answer(callback, "❌ Недоступное сообщение.", show_alert=True)
        return

    ok, err, game = await create_ttt_challenge(
        bot=callback.bot,
        chat_id=msg_obj.chat.id,
        board_id=board_id,
        challenger_id=user_id,
        bet=bet,
        target_user_id=target_user_id,
    )
    if not ok or not game:
        await safe_callback_answer(callback, _strip_html(err), show_alert=True)
        return

    kb = get_ttt_challenge_keyboard(game.game_id)
    sent = None
    try:
        res = await msg_obj.edit_caption(caption=render_game_text(game), reply_markup=kb, parse_mode="HTML")
        if res and not isinstance(res, bool) and hasattr(res, "chat") and hasattr(res, "message_id"):
            sent = res
        elif res is True:
            sent = msg_obj
    except Exception:
        try:
            res = await msg_obj.edit_text(render_game_text(game), reply_markup=kb, parse_mode="HTML")
            if res and not isinstance(res, bool) and hasattr(res, "chat") and hasattr(res, "message_id"):
                sent = res
            elif res is True:
                sent = msg_obj
        except Exception:
            from banner_manager import send_banner_message
            sent = await send_banner_message(
                bot=callback.bot,
                chat_id=msg_obj.chat.id,
                caption=render_game_text(game),
                reply_markup=kb,
                category="ttt",
                parse_mode="HTML"
            )
            if not sent:
                sent = await msg_obj.answer(render_game_text(game), reply_markup=kb, parse_mode="HTML")

    if sent:
        game.msg_id = sent.message_id
        game.player_msgs[user_id] = (sent.chat.id, sent.message_id)
        game.broadcast_msgs.append((sent.chat.id, sent.message_id))

    # Рассылаем карточку активным юзерам борда (throttled background task)
    async def _do_broadcast():
        try:
            from shared_state import board_data as _board_data
            from banner_manager import broadcast_banner_to_users
            if target_user_id is not None:
                active_users = [target_user_id]
            else:
                active_users = list(_board_data.get(board_id, {}).get('users', {}).get('active', []))
            async def _on_sent(uid, mid):
                game.broadcast_msgs.append((uid, mid))
            await broadcast_banner_to_users(
                bot=callback.bot,
                user_ids=active_users,
                exclude_uid=user_id,
                caption=render_game_text(game),
                reply_markup=kb,
                category="ttt",
                parse_mode="HTML",
                on_sent=_on_sent,
            )
        except Exception:
            pass
    spawn_task(_do_broadcast(), name=f"ttt_bcast_cb_{game.game_id}")
    if target_user_id is None:
        _spawn_ttt_open_push(
            bot=callback.bot,
            board_id=board_id,
            challenger_id=user_id,
            game_id=game.game_id,
            bet=bet,
            reply_markup=kb,
            game=game,
        )

    await safe_callback_answer(callback, "⚔️ Вызов выставлен на доску!")


@router.callback_query(F.data.startswith("ttt:join:"))
async def cb_ttt_join(callback: CallbackQuery):
    """Opponent clicks Accept Challenge."""
    user_id = callback.from_user.id
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not parts[2]:
        await safe_callback_answer(callback, "❌ Ошибка данных вызова.", show_alert=True)
        return
    game_id = parts[2]

    ok, err, game = await accept_ttt_challenge(callback.bot, game_id, user_id)
    if not ok or not game:
        logger.warning(f"[TTT] accept FAILED gid={game_id} uid={user_id}: {err}")
        async with ttt_lock:
            g_now = active_ttt_games.get(game_id)
            g_status = getattr(g_now, "status", None) if g_now else None
            is_dead = (g_now is None) or (g_status in ("finished", "cancelled", "active"))
        if is_dead and callback.message and not isinstance(callback.message, InaccessibleMessage):
            dead_text = (
                "⚔️ <b>ВЫЗОВ УЖЕ ПРИНЯТ!</b> Игра идёт на новой доске."
                if g_status == "active"
                else err
            )
            await safe_edit_callback_message(callback, dead_text, reply_markup=None)
        await safe_callback_answer(callback, _strip_html(err), show_alert=True)
        return

    # Transition game screens: neutralize old challenge messages and send fresh banners down
    msg_obj = (
        callback.message
        if (callback.message and not isinstance(callback.message, InaccessibleMessage))
        else None
    )
    raw_opp_chat = getattr(getattr(msg_obj, "chat", None), "id", None) if msg_obj else None
    raw_opp_msg = getattr(msg_obj, "message_id", None) if msg_obj else None
    opp_chat_id = raw_opp_chat if (isinstance(raw_opp_chat, int) and not isinstance(raw_opp_chat, bool)) else None
    opp_msg_id = raw_opp_msg if (isinstance(raw_opp_msg, int) and not isinstance(raw_opp_msg, bool)) else None
    await start_active_ttt_game_screens(
        bot=callback.bot,
        game=game,
        opponent_chat_id=opp_chat_id,
        opponent_msg_id=opp_msg_id
    )
    await safe_callback_answer(callback, "⚔️ Игра началась! Свежая доска отправлена вниз чата ⬇️")


@router.callback_query(F.data.startswith("ttt:mv:"))
async def cb_ttt_move(callback: CallbackQuery):
    """Player clicks on a 3x3 grid cell."""
    user_id = callback.from_user.id
    parts = (callback.data or "").split(":")
    if len(parts) < 4 or not parts[2] or not _is_ascii_digits(parts[3]):
        await safe_callback_answer(callback, "❌ Ошибка данных хода.", show_alert=True)
        return
    game_id = parts[2]
    cell_idx = int(parts[3])

    ok, err, game = await process_ttt_move(callback.bot, game_id, user_id, cell_idx)
    if not ok or not game:
        await safe_callback_answer(callback, _strip_html(err), show_alert=True)
        return

    await sync_ttt_screens(callback.bot, game)
    await safe_callback_answer(callback)


@router.callback_query(F.data.startswith("ttt:ff:"))
async def cb_ttt_surrender(callback: CallbackQuery):
    """Player clicks surrender button."""
    user_id = callback.from_user.id
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not parts[2]:
        await safe_callback_answer(callback, "❌ Ошибка данных.", show_alert=True)
        return
    game_id = parts[2]

    ok, err, game = await surrender_ttt_game(callback.bot, game_id, user_id)
    if not ok or not game:
        await safe_callback_answer(callback, _strip_html(err), show_alert=True)
        return

    await sync_ttt_screens(callback.bot, game)
    await safe_callback_answer(callback, "🏳️ Ты сдался.")


@router.callback_query(F.data.startswith("ttt:cancel:"))
async def cb_ttt_cancel(callback: CallbackQuery):
    """Challenger or target clicks Cancel / Decline Challenge."""
    user_id = callback.from_user.id
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not parts[2]:
        await safe_callback_answer(callback, "❌ Ошибка данных.", show_alert=True)
        return
    game_id = parts[2]

    async with ttt_lock:
        game = active_ttt_games.get(game_id)
        broadcast_msgs = list(getattr(game, "broadcast_msgs", [])) if game else []
        is_target = bool(game and game.target_user_id and game.target_user_id == user_id)

    ok, msg = await cancel_ttt_challenge(game_id, user_id, bot=callback.bot)
    if not ok:
        async with ttt_lock:
            g_now = active_ttt_games.get(game_id)
            g_status = getattr(g_now, "status", None) if g_now else None
            is_dead = (g_now is None) or (g_status in ("finished", "cancelled", "active"))
        if is_dead and callback.message and not isinstance(callback.message, InaccessibleMessage):
            dead_text = (
                "⚔️ <b>ВЫЗОВ УЖЕ ПРИНЯТ!</b> Игра идёт на новой доске."
                if g_status == "active"
                else msg
            )
            await safe_edit_callback_message(callback, dead_text, reply_markup=None)
        await safe_callback_answer(callback, _strip_html(msg), show_alert=True)
        return

    if is_target:
        cancel_text = f"❌ <b>Вызов в крестики-нолики отклонен Аноном [{get_anon_id(user_id)}].</b>"
    else:
        cancel_text = "❌ <b>Вызов в крестики-нолики отменен создателем.</b>"
    msg_obj = (
        callback.message
        if (callback.message and not isinstance(callback.message, InaccessibleMessage))
        else None
    )
    msg_chat_id = getattr(getattr(msg_obj, "chat", None), "id", None) if msg_obj else None
    msg_msg_id = getattr(msg_obj, "message_id", None) if msg_obj else None
    if msg_obj:
        await safe_edit_callback_message(callback, cancel_text, reply_markup=None)

    for chat_id, msg_id in broadcast_msgs:
        if msg_obj and chat_id == msg_chat_id and msg_id == msg_msg_id:
            continue
        await safe_edit_ttt_message(
            bot=callback.bot,
            chat_id=chat_id,
            message_id=msg_id,
            text=cancel_text,
            reply_markup=None
        )

    await safe_callback_answer(callback, _strip_html(msg))


@router.callback_query(F.data.startswith("ttt:refresh:"))
async def cb_ttt_refresh(callback: CallbackQuery):
    """Refreshes remaining turn time on board."""
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not parts[2]:
        await safe_callback_answer(callback, "Ошибка данных", show_alert=False)
        return
    game_id = parts[2]
    async with ttt_lock:
        game = active_ttt_games.get(game_id)
    if not game:
        await safe_callback_answer(callback, "Игра завершена", show_alert=False)
        return
    if callback.message and not isinstance(callback.message, InaccessibleMessage):
        await safe_edit_callback_message(
            callback,
            text=render_game_text(game),
            reply_markup=get_ttt_game_keyboard(game)
        )
    rem = game.get_remaining_time()
    turn_str = "Твой ход!" if callback.from_user and callback.from_user.id == game.current_turn else "Ход соперника"
    await safe_callback_answer(callback, f"⏳ Осталось: {rem}с ({turn_str})", show_alert=False)


@router.callback_query(F.data.startswith("ttt:noop:"))
async def cb_ttt_noop(callback: CallbackQuery):
    """Clicked on an already occupied cell."""
    await safe_callback_answer(callback, "⚠️ Клетка уже занята!", show_alert=False)


@router.callback_query(F.data.startswith("ttt:rematch:"))
async def cb_ttt_rematch(callback: CallbackQuery):
    """Creates a targeted rematch TTT challenge against the previous opponent with the same stake."""
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not parts[2]:
        await safe_callback_answer(callback, "❌ Ошибка данных реванша.", show_alert=True)
        return
    old_game_id = parts[2]
    user_id = callback.from_user.id

    msg_obj = callback.message if (callback.message and not isinstance(callback.message, InaccessibleMessage)) else None
    raw_chat_id = getattr(getattr(msg_obj, "chat", None), "id", None) if msg_obj else None
    raw_msg_id = getattr(msg_obj, "message_id", None) if msg_obj else None
    has_valid_msg_ids = (
        isinstance(raw_chat_id, int) and not isinstance(raw_chat_id, bool)
        and isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool)
    )

    async with ttt_lock:
        old_game = active_ttt_games.get(old_game_id)
        if not old_game:
            if has_valid_msg_ids and callback.bot:
                try:
                    await callback.bot.edit_message_reply_markup(
                        chat_id=raw_chat_id,
                        message_id=raw_msg_id,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(text="🎮 Новая ставка", callback_data="cas:menu:ttt"),
                            InlineKeyboardButton(text="🔙 Меню Казино", callback_data="cas:hub"),
                        ]]),
                    )
                except Exception:
                    pass
            await safe_callback_answer(callback, "❌ Данные прошлой партии устарели. Создай новую через /ttt.", show_alert=True)
            return
        if getattr(old_game, "status", None) in ("waiting", "accepting", "active"):
            await safe_callback_answer(callback, "⏳ Партия ещё не завершена!", show_alert=True)
            return
        if user_id not in (old_game.challenger_id, old_game.opponent_id) or not old_game.opponent_id:
            await safe_callback_answer(callback, "❌ Ты не участвовал в этой партии!", show_alert=True)
            return
        if getattr(old_game, "rematch_used", False):
            closed_kb = get_ttt_game_keyboard(old_game, include_rematch=False)
            closed_text = render_game_text(old_game)
            if has_valid_msg_ids and callback.bot:
                await safe_edit_ttt_message(callback.bot, raw_chat_id, raw_msg_id, closed_text, closed_kb)
            await safe_callback_answer(callback, "⚠️ Реванш по этой партии уже был отправлен!", show_alert=True)
            return
        if getattr(old_game, "rematch_in_flight", False):
            await safe_callback_answer(callback, "⏳ Реванш уже создаётся...", show_alert=True)
            return
        old_game.rematch_in_flight = True
        bet = old_game.bet
        board_id = old_game.board_id
        other_player = old_game.opponent_id if user_id == old_game.challenger_id else old_game.challenger_id

    target_chat_id = raw_chat_id if (isinstance(raw_chat_id, int) and not isinstance(raw_chat_id, bool)) else user_id

    try:
        ok, err, new_game = await create_ttt_challenge(
            bot=callback.bot,
            chat_id=target_chat_id,
            board_id=board_id,
            challenger_id=user_id,
            bet=bet,
            target_user_id=other_player,
        )
    except Exception:
        async with ttt_lock:
            if old_game:
                old_game.rematch_in_flight = False
        raise

    if not ok or not new_game:
        async with ttt_lock:
            old_game.rematch_in_flight = False
        await safe_callback_answer(callback, _strip_html(err), show_alert=True)
        return

    async with ttt_lock:
        old_game.rematch_in_flight = False
        old_game.rematch_used = True
        old_player_locs = list(dict.fromkeys(getattr(old_game, "player_msgs", {}).values()))
    if has_valid_msg_ids and (raw_chat_id, raw_msg_id) not in old_player_locs:
        old_player_locs.append((raw_chat_id, raw_msg_id))

    if callback.bot and old_player_locs:
        closed_text = render_game_text(old_game)
        closed_kb = get_ttt_game_keyboard(old_game, include_rematch=False)
        for old_c_id, old_m_id in old_player_locs:
            if (
                isinstance(old_c_id, int) and not isinstance(old_c_id, bool)
                and isinstance(old_m_id, int) and not isinstance(old_m_id, bool)
            ):
                await safe_edit_ttt_message(callback.bot, old_c_id, old_m_id, closed_text, closed_kb)

    await safe_callback_answer(callback, "⚔️ Вызов на реванш отправлен!")

    kb = get_ttt_challenge_keyboard(new_game.game_id)
    card_text = render_game_text(new_game)
    sent_msg = None
    if callback.bot:
        from banner_manager import send_banner_message
        sent_msg = await send_banner_message(
            bot=callback.bot,
            chat_id=target_chat_id,
            caption=card_text,
            reply_markup=kb,
            category="ttt",
            parse_mode="HTML",
        )
    if not sent_msg and msg_obj:
        try:
            sent_msg = await msg_obj.answer(card_text, reply_markup=kb, parse_mode="HTML")
        except Exception as e:
            logger.debug(f"[TTT] rematch fallback answer failed: {e}")
    if not sent_msg and callback.bot:
        try:
            sent_msg = await callback.bot.send_message(
                chat_id=target_chat_id,
                text=card_text,
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception as e:
            logger.debug(f"[TTT] rematch send_message failed: {e}")
    if sent_msg:
        raw_sent_chat = getattr(getattr(sent_msg, "chat", None), "id", None)
        sent_chat_id = raw_sent_chat if (isinstance(raw_sent_chat, int) and not isinstance(raw_sent_chat, bool)) else target_chat_id
        raw_sent_mid = getattr(sent_msg, "message_id", None)
        if isinstance(raw_sent_mid, int) and not isinstance(raw_sent_mid, bool):
            async with ttt_lock:
                new_game.msg_id = raw_sent_mid
                new_game.player_msgs[user_id] = (sent_chat_id, raw_sent_mid)
                new_game.broadcast_msgs.append((sent_chat_id, raw_sent_mid))

    if other_player and other_player != target_chat_id and callback.bot:
        try:
            bcast_sent = await callback.bot.send_message(
                chat_id=other_player,
                text=card_text,
                reply_markup=kb,
                parse_mode="HTML",
            )
            if bcast_sent:
                raw_bcast_mid = getattr(bcast_sent, "message_id", None)
                if isinstance(raw_bcast_mid, int) and not isinstance(raw_bcast_mid, bool):
                    async with ttt_lock:
                        new_game.broadcast_msgs.append((other_player, raw_bcast_mid))
        except Exception:
            pass


# ============================================================================
# BACKGROUND WATCHDOG FOR CHALLENGE EXPIRATION
# ============================================================================

async def ttt_watchdog_step(bot=None):
    """
    Checks active TTT games: cleans expired pending challenges (10 min)
    and removes finished games after 60 seconds.
    Snapshots under ttt_lock and performs all DB I/O strictly outside ttt_lock.
    """
    now = time.time()
    expired_pending = []
    refunded_pending = set()
    muted_pending = []
    live_tick_games = []
    timeout_active_games = []
    waiting_snapshots = []

    async with ttt_lock:
        for gid, game in list(active_ttt_games.items()):
            if game.status == "finished":
                fin_ts = getattr(game, 'finished_at', 0.0) or game.created_at
                if now - fin_ts > 60:
                    active_ttt_games.pop(gid, None)
                    for uid in (game.challenger_id, getattr(game, 'opponent_id', None), getattr(game, 'target_user_id', None)):
                        if uid and user_active_ttt_session.get(uid) == gid:
                            user_active_ttt_session.pop(uid, None)
                continue
            if game.status == "active":
                if (now - game.turn_start_time) > TURN_TIMEOUT_SECONDS:
                    timeout_active_games.append(gid)
                else:
                    last_tick = getattr(game, 'last_tick_ts', 0.0) or game.turn_start_time
                    if now - last_tick >= 15.0:
                        game.last_tick_ts = now
                        live_tick_games.append(gid)
            elif game.status == "waiting":
                waiting_snapshots.append((
                    gid,
                    game.challenger_id,
                    getattr(game, 'target_user_id', None),
                    game.board_id,
                    game.created_at,
                    getattr(game, "escrowed", False),
                    game.bet,
                ))

    for gid, ch_id, tgt_id, b_id, created_at, escrowed, bet in waiting_snapshots:
        try:
            db = await get_pool()
            ch_restrict = await _is_ttt_user_restricted(db, ch_id, b_id)
        except Exception:
            ch_restrict = None

        if ch_restrict:
            should_refund_muted = False
            async with ttt_lock:
                game = active_ttt_games.get(gid)
                if game and game.status == "waiting":
                    game.status = "finished"
                    game.finished_at = now
                    game.finish_reason = "cancelled"
                    should_refund_muted = bool(getattr(game, "escrowed", False) and ch_id and bet > 0)
                    if user_active_ttt_session.get(ch_id) == gid:
                        user_active_ttt_session.pop(ch_id, None)
                    if tgt_id and user_active_ttt_session.get(tgt_id) == gid:
                        user_active_ttt_session.pop(tgt_id, None)
                    muted_pending.append((gid, ch_restrict))
            if should_refund_muted:
                try:
                    db_inst = await get_pool()
                    async with db_lock:
                        async with db_transaction(db_inst):
                            await add_user_global_balance(db_inst, ch_id, b_id, bet)
                            await record_user_transaction(db_inst, ch_id, bet, "ttt", f"Возврат ставки: вызов #{gid} аннулирован")
                except Exception as ex_ref:
                    logger.error(f"[TTT] restricted refund error: {ex_ref}")
        elif (now - created_at) > CHALLENGE_TIMEOUT_SECONDS:
            should_refund = False
            async with ttt_lock:
                game = active_ttt_games.get(gid)
                if game and game.status == "waiting":
                    game.status = "finished"
                    game.finished_at = now
                    game.finish_reason = "cancelled"
                    should_refund = bool(getattr(game, "escrowed", False) and ch_id and bet > 0)
                    if user_active_ttt_session.get(ch_id) == gid:
                        user_active_ttt_session.pop(ch_id, None)
                    if tgt_id and user_active_ttt_session.get(tgt_id) == gid:
                        user_active_ttt_session.pop(tgt_id, None)
                    expired_pending.append(gid)
            if should_refund:
                refunded_pending.add(gid)
                try:
                    db_inst = await get_pool()
                    async with db_lock:
                        async with db_transaction(db_inst):
                            await add_user_global_balance(db_inst, ch_id, b_id, bet)
                            await record_user_transaction(db_inst, ch_id, bet, "ttt", f"Возврат ставки: таймаут вызова #{gid}")
                except Exception as ex_ref:
                    logger.error(f"[TTT] timeout refund error: {ex_ref}")

    # 0. Handle timed-out active games (fail-safe watchdog)
    for gid in timeout_active_games:
        async with ttt_lock:
            game = active_ttt_games.get(gid)
            if not game or game.status != "active":
                continue
            loser_id = game.current_turn
            winner_id = game.opponent_id if loser_id == game.challenger_id else game.challenger_id
            game.status = "finished"
            game.finished_at = now
            game.winner_id = winner_id
            game.finish_reason = "timeout"
            if game.timeout_task and not game.timeout_task.done():
                game.timeout_task.cancel()
            if user_active_ttt_session.get(game.challenger_id) == gid:
                user_active_ttt_session.pop(game.challenger_id, None)
            if game.opponent_id and user_active_ttt_session.get(game.opponent_id) == gid:
                user_active_ttt_session.pop(game.opponent_id, None)

        db = await get_pool()
        is_burn_rake = game.pot > 50000
        if is_burn_rake:
            rake = max(5, int(game.pot * 0.10))
            rake_desc = f" (сожжён рейк 10%: -{rake:,} ₪)"
        else:
            rake = max(1, int(game.pot * ABU_WIN_RAKE_PERCENT))
            rake_desc = ""
        net_win = game.pot - rake
        async with db_lock:
            async with db_transaction(db):
                await add_user_global_balance(db, winner_id, game.board_id, net_win)
                if not is_burn_rake:
                    await add_to_abu_fund(db, rake, donor_id=winner_id, reason="Рейк с таймаута в КН")
                await record_user_transaction(
                    db, winner_id, net_win, "ttt",
                    f"Техническая победа (таймаут) в КН против [{get_anon_id(loser_id)}]{rake_desc}"
                )
        bot_to_use = bot or game.bot_instance
        if bot_to_use:
            await sync_ttt_screens(bot_to_use, game)
            winner_anon = get_anon_id(winner_id)
            loser_anon = get_anon_id(loser_id)
            punchline = random.choice(TTT_TIMEOUT_PUNCHLINES)
            announcement = (
                f"💤 <b>[КРЕСТИКИ-НОЛИКИ / ТАЙМАУТ]</b>\n"
                f"<b>Анон [{loser_anon}]</b> не справился с таймером 120 сек в битве на <b>{game.pot:,} ₪</b>!\n\n"
                f"🏆 Техническая победа присуждается <b>Анону [{winner_anon}]</b>!\n"
                f"💰 Чистый занос: <code>+{net_win:,} ₪</code> <i>(Рейк Абу: {rake:,} ₪)</i>\n\n"
                f"<i>{punchline}</i>"
            )
            win_notify_text = (
                f"👑 <b>ПОБЕДА В КРЕСТИКАХ-НОЛИКАХ #{gid}!</b>\n\n"
                f"👤 Соперник: <b>Анон [{loser_anon}]</b>\n"
                f"Соперник пропустил таймер хода (120 сек).\n"
                f"💰 Твой чистый выигрыш: <b>+{net_win:,} ₪</b> (банк {game.pot:,} ₪ за вычетом рейка {rake:,} ₪ в Казну Абу) зачислен на баланс!"
            )
            lose_notify_text = (
                f"⏱️ <b>ТАЙМАУТ В КРЕСТИКАХ-НОЛИКАХ #{gid}</b>\n\n"
                f"👤 Соперник: <b>Анон [{winner_anon}]</b>\n"
                f"Ты не сделал ход за 120 секунд (техническое поражение).\n"
                f"💸 Списано: <b>-{game.bet:,} ₪</b>."
            )
            spawn_task(send_pvp_direct_notification(bot_to_use, winner_id, win_notify_text), name="pvp_notify_ttt_timeout_win")
            spawn_task(send_pvp_direct_notification(bot_to_use, loser_id, lose_notify_text), name="pvp_notify_ttt_timeout_lose")
            await publish_ttt_board_announcement(bot_to_use, game.board_id, announcement)

    # 1. Live countdown updates (active)
    for gid in live_tick_games:
        async with ttt_lock:
            game = active_ttt_games.get(gid)
            if not game or game.status != "active":
                continue
        bot_to_use = bot or game.bot_instance
        if bot_to_use and game:
            await sync_ttt_screens(bot_to_use, game)

    # 2. Handle expired challenges
    for gid in expired_pending:
        async with ttt_lock:
            game = active_ttt_games.get(gid)
        if not game:
            continue
        bot_to_use = bot or game.bot_instance
        ref_clause_dm = "ставка возвращена на баланс" if gid in refunded_pending else "ставка не списывалась"
        ref_clause_pub = "ставка возвращена" if gid in refunded_pending else "ставка не списана"
        if bot_to_use and game.challenger_id:
            exp_dm_text = (
                f"⏳ <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ ИСТЕК</b>\n\n"
                f"Ни один анон не принял твой вызов на <b>{game.bet:,} ₪</b> за 10 минут.\n"
                f"Вызов аннулирован, {ref_clause_dm}."
            )
            spawn_task(send_pvp_direct_notification(bot_to_use, game.challenger_id, exp_dm_text), name="pvp_notify_ttt_expired")

        exp_board_text = (
            "⏳ <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ ИСТЕК!</b>\n\n"
            "Ни один анон не принял вызов за 10 минут.\n"
            f"Вызов аннулирован, {ref_clause_pub}."
        )
        if bot_to_use and getattr(game, "broadcast_msgs", None):
            for chat_id, msg_id in list(game.broadcast_msgs):
                await safe_edit_ttt_message(
                    bot=bot_to_use,
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=exp_board_text,
                    reply_markup=None
                )
        elif bot_to_use and game.chat_id and game.msg_id:
            await safe_edit_ttt_message(
                bot=bot_to_use,
                chat_id=game.chat_id,
                message_id=game.msg_id,
                text=exp_board_text,
                reply_markup=None
            )

    # 3. Handle muted/isolated/banned pending challenges
    for item in muted_pending:
        gid, r_reason = item if isinstance(item, tuple) else (item, "muted")
        async with ttt_lock:
            game = active_ttt_games.get(gid)
        if not game:
            continue
        bot_to_use = bot or game.bot_instance
        if r_reason == "isolated":
            dm_text = (
                "🧘 <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ АННУЛИРОВАН</b>\n\n"
                "В режиме самоизоляции игры запрещены. Ставка не списана."
            )
            muted_text = (
                "❌ <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ АННУЛИРОВАН</b>\n\n"
                "Игра отменена, ставка не списана."
            )
        elif r_reason == "banned":
            dm_text = muted_text = (
                "⛔ <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ АННУЛИРОВАН</b>\n\n"
                "Создатель вызова был заблокирован. Игра отменена, ставка не списана."
            )
        else:
            dm_text = muted_text = (
                "🔇 <b>ВЫЗОВ В КРЕСТИКИ-НОЛИКИ АННУЛИРОВАН</b>\n\n"
                "Создатель вызова был замучен. Игра отменена, ставка не списана."
            )
        if bot_to_use and game.challenger_id:
            spawn_task(send_pvp_direct_notification(bot_to_use, game.challenger_id, dm_text), name="pvp_notify_ttt_muted")

        if bot_to_use and getattr(game, "broadcast_msgs", None):
            for chat_id, msg_id in list(game.broadcast_msgs):
                await safe_edit_ttt_message(
                    bot=bot_to_use,
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=muted_text,
                    reply_markup=None
                )
        elif bot_to_use and game.chat_id and game.msg_id:
            await safe_edit_ttt_message(
                bot=bot_to_use,
                chat_id=game.chat_id,
                message_id=game.msg_id,
                text=muted_text,
                reply_markup=None
            )


async def start_ttt_watchdog_loop(bot):
    """Continuous background watchdog loop for TTT challenge expiration and live updates."""
    logger.info("TTT watchdog loop started.")
    while True:
        try:
            await ttt_watchdog_step(bot)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in ttt_watchdog_loop: {e}")
        await asyncio.sleep(2.5)
