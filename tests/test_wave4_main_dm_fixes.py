# -*- coding: utf-8 -*-
"""Wave 4 Worker 3 verification tests for main.py and help_text.py fixes."""

import ast
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import BotCommandScopeChat, BotCommandScopeDefault, Chat, Message, User

import bank_engine
import criminal_syndicate_engine
import help_text
import main


ROOT = Path(__file__).resolve().parent.parent


def _get_commands_for_handler(router, func_name: str) -> set[str]:
    cmds: set[str] = set()
    for handler in router.message.handlers:
        if getattr(handler.callback, "__name__", None) == func_name:
            for flt in getattr(handler, "filters", []):
                cb = getattr(flt, "callback", None)
                for src in (flt, cb):
                    if src is not None and hasattr(src, "commands"):
                        for c in src.commands:
                            cmds.add(c.lower() if isinstance(c, str) else str(c).lower())
    return cmds


def _make_msg(
    *,
    user_id: int = 1001,
    chat_id: int = 1001,
    chat_type: str = "private",
    text: str = "",
    caption: str | None = None,
    reply_to: object | None = None,
    photo: object | None = None,
) -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.from_user = MagicMock(spec=User, id=user_id, is_bot=False, username="tester", first_name="Test")
    msg.chat = MagicMock(spec=Chat, id=chat_id, type=chat_type)
    msg.text = text
    msg.caption = caption
    msg.message_id = 42
    msg.reply_to_message = reply_to
    msg.photo = photo
    msg.video = None
    msg.animation = None
    msg.voice = None
    msg.audio = None
    msg.document = None
    msg.sticker = None
    msg.video_note = None
    msg.answer = AsyncMock()
    msg.answer_photo = AsyncMock()
    msg.reply = AsyncMock()
    msg.delete = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.id = 999000
    msg.bot.send_message = AsyncMock()
    msg.bot.send_photo = AsyncMock()
    msg.bot.send_video = AsyncMock()
    msg.bot.send_animation = AsyncMock()
    msg.bot.send_voice = AsyncMock()
    msg.bot.send_audio = AsyncMock()
    msg.bot.send_document = AsyncMock()
    msg.bot.send_sticker = AsyncMock()
    msg.bot.send_video_note = AsyncMock()
    msg.bot.get_me = AsyncMock(return_value=MagicMock(username="test_tgach_bot"))
    return msg


# =============================================================================
# 1. Shadowed commands disambiguation
# =============================================================================

def test_all_10_shadowed_commands_disambiguated():
    slop_cmds = _get_commands_for_handler(main.dp, "cmd_toggle_ai_slop")
    roast_cmds = _get_commands_for_handler(main.dp, "cmd_roast")
    assert "roast" not in slop_cmds and "roasts" not in slop_cmds
    assert {"slop", "слоп", "нейрослоп", "ai_slop"}.issubset(slop_cmds)
    assert "roast" in roast_cmds

    lootbox_cmds = _get_commands_for_handler(main.dp, "cmd_lootbox")
    bank_cmds = _get_commands_for_handler(bank_engine.bank_router, "cmd_bank")
    assert "safe" not in lootbox_cmds and "сейф" not in lootbox_cmds
    assert {"lootbox", "кейс", "open_safe", "gold_safe", "trash_safe", "whale_safe"}.issubset(lootbox_cmds)
    assert {"safe", "сейф"}.issubset(bank_cmds)

    unequip_cmds = _get_commands_for_handler(main.dp, "cmd_unequip")
    withdraw_cmds = _get_commands_for_handler(bank_engine.bank_router, "cmd_withdraw")
    assert "снять" not in unequip_cmds
    assert {"unequip", "раздеться", "снять_шмот"}.issubset(unequip_cmds)
    assert "снять" in withdraw_cmds

    accept_cmds = _get_commands_for_handler(main.dp, "cmd_accept_shortcut")
    arrest_cmds = _get_commands_for_handler(criminal_syndicate_engine.criminal_router, "cmd_arrest")
    assert "принять" not in accept_cmds
    assert {"accept", "принять_дуэль"}.issubset(accept_cmds)
    assert "принять" in arrest_cmds

    passport_cmds = _get_commands_for_handler(main.dp, "cmd_passport")
    fake_passport_cmds = _get_commands_for_handler(criminal_syndicate_engine.criminal_router, "cmd_fake_passport")
    assert "паспорт" not in passport_cmds
    assert {"passport", "me", "profile", "профиль", "я"}.issubset(passport_cmds)
    assert {"fake_passport", "паспорт"}.issubset(fake_passport_cmds)

    craft_cmds = _get_commands_for_handler(main.dp, "cmd_craft")
    create_cmds = _get_commands_for_handler(main.dp, "cmd_create_fsm_entry")
    assert "создать" not in craft_cmds
    assert {"craft", "крафт", "скрафтить"}.issubset(craft_cmds)
    assert "создать" in create_cmds

    flag_ua_cmds = _get_commands_for_handler(main.dp, "cmd_flag_ua")
    slava_cmds = _get_commands_for_handler(main.dp, "cmd_slavaukraine")
    assert "ukraine" not in flag_ua_cmds and "ukraine" in slava_cmds

    psych_cmds = _get_commands_for_handler(main.dp, "cmd_psychiatry")
    cure_cmds = _get_commands_for_handler(main.dp, "cmd_cure")
    assert "аминазин" not in psych_cmds and "аминазин" in cure_cmds

    schizopill_cmds = _get_commands_for_handler(main.dp, "cmd_schizopill")
    schizo_mode_cmds = _get_commands_for_handler(main.dp, "cmd_schizo")
    assert "schizo" not in schizopill_cmds and "schizo" in schizo_mode_cmds

    casino_cmds = _get_commands_for_handler(main.dp, "cmd_casino_hub")
    roll_cmds = _get_commands_for_handler(main.dp, "cmd_roll")
    assert "рулетка" not in casino_cmds and "рулетка" in roll_cmds

    amulet_cmds = _get_commands_for_handler(main.dp, "cmd_amulet")
    assert "unamulet" in amulet_cmds and "unamület" not in amulet_cmds


# =============================================================================
# 2. Telegram `/` menu cap and whois restriction
# =============================================================================

@pytest.mark.asyncio
async def test_setup_bot_commands_menu_trimmed_and_whois_admin_only():
    mock_bot = MagicMock()
    mock_bot.set_my_commands = AsyncMock()
    with patch("main.ADMIN_IDS", [555111]):
        await main.setup_bot_commands({"b": mock_bot})

    by_scope = {}
    for call in mock_bot.set_my_commands.call_args_list:
        cmds = call.args[0]
        scope = call.kwargs.get("scope")
        by_scope[type(scope)] = cmds

    default_cmds = by_scope[BotCommandScopeDefault]
    admin_cmds = by_scope[BotCommandScopeChat]
    assert 95 <= len(default_cmds) <= 100
    assert len(admin_cmds) <= 100
    assert "whois" not in {c.command for c in default_cmds}
    assert "whois" in {c.command for c in admin_cmds}


# =============================================================================
# 3. /report on anonymous web posts & JP typo
# =============================================================================

@pytest.mark.asyncio
async def test_report_allows_anon_site_post_and_blocks_real_bot(isolated_test_db):
    db = isolated_test_db
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, stream) "
        "VALUES (593558, 'b', 0, ?, ?, 'ru')",
        (json.dumps({"type": "text", "text": "anon web post"}), time.time()),
    )
    await db.commit()

    main._REPORT_USER_COOLDOWNS.clear()
    spawned = []
    def _fake_spawn(coro, *args, **kwargs):
        spawned.append(coro)
        return MagicMock()

    msg = _make_msg(user_id=2001, text="/report 593558 spam")
    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.get_post_by_num", AsyncMock(return_value={"post_num": 593558, "author_id": 0, "board_id": "b", "is_bot": False})), \
         patch("main.BOARD_CONFIG", {"b": {"admins": set()}}), \
         patch("main.spawn_task", side_effect=_fake_spawn), \
         patch("main.process_report_pipeline", new_callable=AsyncMock) as mock_pipeline:
        await main.cmd_report(msg, board_id="b", stream="ru")
        for c in spawned:
            c.close()

    all_replies = " ".join(str(c.args[0]) for c in msg.answer.call_args_list if c.args)
    assert "Жалоба на бота?" not in all_replies
    assert mock_pipeline.called
    assert mock_pipeline.call_args.kwargs["post_num"] == 593558
    assert mock_pipeline.call_args.kwargs["author_id"] == 0

    # Real bot target in JP uses 報 (not 报)
    msg_jp = _make_msg(user_id=2002, text="/report 593559 test")
    with patch("main.ENABLE_MULTILANG", True), \
         patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.get_post_by_num", AsyncMock(return_value={"post_num": 593559, "author_id": 0, "board_id": "b", "is_bot": True})), \
         patch("main.spawn_task", side_effect=lambda coro, *a, **kw: (coro.close(), MagicMock())[1]):
        await main.cmd_report(msg_jp, board_id="b", stream="jp")

    jp_reply = msg_jp.answer.call_args[0][0]
    assert "通報" in jp_reply and "通报" not in jp_reply


# =============================================================================
# 4. cmd_whisper dedup, rate limit, reply context, and media forwarding
# =============================================================================

@pytest.mark.asyncio
async def test_whisper_dedup_ratelimit_context_and_media():
    main._WHISPER_DEDUP_CACHE.clear()
    main._WHISPER_RATE_CACHE.clear()

    replied = MagicMock()
    replied.chat = MagicMock(id=1001)
    replied.message_id = 77
    replied.text = "Пост #123456\nОчень важный текст про котов"
    replied.caption = None

    with patch("main.get_pool", AsyncMock(return_value=MagicMock())), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("main.get_author_id_by_reply", AsyncMock(return_value=3003)), \
         patch("post_helpers.extract_post_num_from_message", return_value=123456), \
         patch("main.BOARD_CONFIG", {"b": {"admins": set()}}):

        # 1. First whisper includes post_num + snippet
        m1 = _make_msg(user_id=2001, text="/whisper Привет, анон!", reply_to=replied)
        await main.cmd_whisper(m1, board_id="b")
        assert m1.bot.send_message.call_count == 1
        dm_text = m1.bot.send_message.call_args[0][1]
        assert "#123456" in dm_text
        assert "Очень важный текст" in dm_text

        # 2. Duplicate (case/whitespace normalized) within 15s blocked
        m2 = _make_msg(user_id=2001, text="/whisper   привет,   анон! ", reply_to=replied)
        await main.cmd_whisper(m2, board_id="b")
        assert m2.bot.send_message.call_count == 0
        assert "уже был отправлен" in m2.answer.call_args[0][0]

        # 3. Rate limit: 2 allowed per 60s (after 10s interval), 3rd blocked
        main._WHISPER_RATE_CACHE[(2001, 3003)] = [time.time() - 20.0, time.time() - 12.0]
        m3 = _make_msg(user_id=2001, text="/whisper Другой текст", reply_to=replied)
        await main.cmd_whisper(m3, board_id="b")
        assert m3.bot.send_message.call_count == 0
        assert "Слишком частые" in m3.answer.call_args[0][0]

        # 4. Media-only whisper forwards photo with context caption
        main._WHISPER_DEDUP_CACHE.clear()
        main._WHISPER_RATE_CACHE.clear()
        fake_photo = [MagicMock(file_id="fid_photo_1", file_unique_id="uid_photo_1")]
        m_media = _make_msg(user_id=2001, text="/whisper", reply_to=replied, photo=fake_photo)
        await main.cmd_whisper(m_media, board_id="b")
        assert m_media.bot.send_photo.call_count == 1
        assert m_media.bot.send_photo.call_args.kwargs["photo"] == "fid_photo_1"
        assert "#123456" in m_media.bot.send_photo.call_args.kwargs["caption"]

        # 5. Empty whisper (no text, no media) returns honest guidance
        m_empty = _make_msg(user_id=2001, text="/whisper", reply_to=replied)
        await main.cmd_whisper(m_empty, board_id="b")
        assert m_empty.bot.send_message.call_count == 0
        assert "фото" in m_empty.answer.call_args[0][0]


# =============================================================================
# 5. Hot Threads digest filtering
# =============================================================================

@pytest.mark.asyncio
async def test_hot_threads_digest_filters_stale_shadow_low_posts_and_spam(isolated_test_db):
    db = isolated_test_db
    now = time.time()

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, stream, is_shadow) VALUES (10, 'b', 1, ?, ?, 'ru', 0)",
        (json.dumps({"text": "Нормальное обсуждение"}), now - 3600),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, stream, is_shadow) VALUES (11, 'b', 2, ?, ?, 'ru', 1)",
        (json.dumps({"text": "Теневой пост"}), now - 3600),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, stream, is_shadow) VALUES (12, 'b', 3, ?, ?, 'ru', 0)",
        (json.dumps({"text": "Продаю фоточки, пиши в лс @scam_shop"}), now - 3600),
    )
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived) VALUES ('t_good', 'b', 10, 'Свежий тред', ?, 0)",
        (now - 3600,),
    )
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived) VALUES ('t_old', 'b', 10, 'Старый тред', ?, 0)",
        (now - 72 * 3600,),
    )
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived) VALUES ('t_shadow', 'b', 11, 'Теневой тред', ?, 0)",
        (now - 3600,),
    )
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived) VALUES ('t_spam', 'b', 12, 'Интим чат', ?, 0)",
        (now - 3600,),
    )
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived) VALUES ('t_low', 'b', 10, 'Пустой тред', ?, 0)",
        (now - 3600,),
    )
    await db.commit()

    candidates = [
        {"thread_id": "t_good", "board_id": "b", "title": "Свежий тред", "posts_count": 5},
        {"thread_id": "t_old", "board_id": "b", "title": "Старый тред", "posts_count": 99},
        {"thread_id": "t_shadow", "board_id": "b", "title": "Теневой тред", "posts_count": 50},
        {"thread_id": "t_spam", "board_id": "b", "title": "Интим чат", "posts_count": 40},
        {"thread_id": "t_low", "board_id": "b", "title": "Пустой тред", "posts_count": 1},
        {"thread_id": "t_deleted", "board_id": "b", "title": "Удалённый тред", "posts_count": 10},
    ]

    result = await main._filter_hot_threads_for_digest(candidates, now_ts=now, db=db)
    assert [t["thread_id"] for t in result] == ["t_good"]
    assert main._is_hot_digest_spam("Продаю фоточки @anon_shop") is True
    assert main._is_hot_digest_spam("Обычный пятничный тред") is False


# =============================================================================
# 6. No Telegram network calls inside db_lock in fixed handlers
# =============================================================================

def test_no_network_calls_inside_db_lock_for_fixed_handlers():
    import inspect
    import textwrap

    target_funcs = (
        "cmd_color",
        "cmd_amulet",
        "cmd_repair",
        "callback_repair_all",
        "cmd_rob",
        "cmd_daily",
        "_handle_duel_create",
        "cmd_dossier",
    )
    net_attrs = {"answer", "reply", "edit_text", "edit_caption", "delete", "send_message"}
    offenders = []

    for func_name in target_funcs:
        fn = getattr(main, func_name)
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        for sub in ast.walk(tree):
            if isinstance(sub, ast.AsyncWith):
                uses_db_lock = any(
                    (isinstance(item.context_expr, ast.Name) and item.context_expr.id == "db_lock")
                    for item in sub.items
                )
                if not uses_db_lock:
                    continue
                for inner in ast.walk(sub):
                    if isinstance(inner, ast.Call):
                        if isinstance(inner.func, ast.Attribute) and inner.func.attr in net_attrs:
                            offenders.append((func_name, inner.lineno, inner.func.attr))
                        elif isinstance(inner.func, ast.Name) and inner.func.id in {"send_banner_message", "safe_callback_answer"}:
                            offenders.append((func_name, inner.lineno, inner.func.id))

    assert offenders == [], f"Network calls still inside db_lock: {offenders}"


# =============================================================================
# 7. TOCTOU fixes, HTML escaping, cmd_start fallback, rescue prices, help_text
# =============================================================================

@pytest.mark.asyncio
async def test_cmd_use_debuff_timestamps_price_and_gold_safe(isolated_test_db):
    db = isolated_test_db
    uid = 4001
    now = int(time.time())
    # Only an EXPIRED debuff -> must NOT cure or consume pills_gun
    items = {"shit_until": now - 100, "pills_gun": True}
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items, cursed_until) VALUES (?, 'b', 5000, ?, 0)",
        (uid, json.dumps(items)),
    )
    await db.commit()

    with patch("main.get_pool", AsyncMock(return_value=db)):
        m_help = _make_msg(user_id=uid, text="/use")
        await main.cmd_use(m_help, board_id="b")
        assert "/use взятка" not in m_help.reply.call_args[0][0]

        m_exp = _make_msg(user_id=uid, text="/use аптечка")
        await main.cmd_use(m_exp, board_id="b")
        assert "нет активных дебаффов" in m_exp.reply.call_args[0][0]

        # Missing trash lootbox says 150 ₪ (not 50 ₪)
        m_no_box = _make_msg(user_id=uid, text="/use кейс")
        await main.cmd_use(m_no_box, board_id="b")
        assert "150 ₪" in m_no_box.reply.call_args[0][0]
        assert "(50 ₪)" not in m_no_box.reply.call_args[0][0]

        # Open gold safe from inventory atomically
        items_gold = {"lootbox_gold": 1}
        await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ?", (json.dumps(items_gold), uid))
        await db.commit()
        m_gold = _make_msg(user_id=uid, text="/use сейф")
        await main.cmd_use(m_gold, board_id="b")
        assert "ЗОЛОТОЙ СЕЙФ ИЗ РЮКЗАКА ОТКРЫТ" in m_gold.reply.call_args[0][0]
        async with db.execute("SELECT active_items FROM Users WHERE user_id = ?", (uid,)) as cur:
            saved = json.loads((await cur.fetchone())[0])
        assert saved.get("lootbox_gold", 0) == 0


@pytest.mark.asyncio
async def test_cmd_craft_and_html_escaping_and_cmd_work_no_leak(isolated_test_db):
    db = isolated_test_db
    uid = 4002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000, ?)",
        (uid, json.dumps({"lockpick": 5})),
    )
    await db.commit()

    with patch("main.get_pool", AsyncMock(return_value=db)):
        m_craft = _make_msg(user_id=uid, text="/craft master_key")
        await main.cmd_craft(m_craft, board_id="b")
        assert "КРАФТ УСПЕШЕН" in m_craft.reply.call_args[0][0]
        async with db.execute("SELECT active_items FROM Users WHERE user_id = ?", (uid,)) as cur:
            saved = json.loads((await cur.fetchone())[0])
        assert saved["lockpick"] == 0 and saved["master_key"] == 1

        # Escaping user input
        m_bad_craft = _make_msg(user_id=uid, text="/craft <script>x</script>")
        await main.cmd_craft(m_bad_craft, board_id="b")
        assert "<script>" not in m_bad_craft.reply.call_args[0][0]
        assert "&lt;script&gt;" in m_bad_craft.reply.call_args[0][0]

        m_bad_buy = _make_msg(user_id=uid, text="/buy <img src=x>")
        await main.cmd_buy(m_bad_buy, board_id="b")
        assert "<img" not in m_bad_buy.reply.call_args[0][0]

        m_bad_rep = _make_msg(user_id=uid, text="/repair <b>bad</b>")
        await main.cmd_repair(m_bad_rep, board_id="b")
        assert "<b>bad</b>" not in m_bad_rep.answer.call_args[0][0]

    # cmd_work hides internal exception details
    m_work = _make_msg(user_id=uid, text="/work")
    with patch("main._build_work_card", AsyncMock(side_effect=RuntimeError("SECRET_INTERNAL_TRACE"))):
        await main.cmd_work(m_work, board_id="b")
    assert "SECRET_INTERNAL_TRACE" not in m_work.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_cmd_start_and_welcome_fallback_and_thread_cooldown():
    # 1. send_welcome_sequence falls back to bot.send_message if send_banner_message returns None
    bot = MagicMock()
    bot.send_message = AsyncMock()
    with patch("banner_manager.send_banner_message", AsyncMock(return_value=None)), \
         patch("asyncio.sleep", AsyncMock()):
        ok = await main.send_welcome_sequence(bot, chat_id=5001, board_id="b", stream="ru")
    assert ok is True
    assert bot.send_message.call_count == 2  # primary fallback + secondary welcome

    # 2. cmd_start in private chat falls back to message.answer if send_banner_message returns None
    main.board_data.setdefault("b", {"users": {"active": set(), "banned": set()}, "user_settings": {}})
    main.board_data["b"]["users"]["active"].add(5002)
    m_start = _make_msg(user_id=5002, chat_id=5002, chat_type="private", text="/start")
    with patch("banner_manager.send_banner_message", AsyncMock(return_value=None)):
        await main.cmd_start(m_start, state=AsyncMock(), board_id="b", stream="ru")
    assert m_start.answer.called
    assert "ТГАЧ" in m_start.answer.call_args[0][0]

    # 3. cmd_start on THREAD_BOARDS cooldown replies instead of silent delete
    main.user_last_thread_action[5003] = time.time()
    m_cd = _make_msg(user_id=5003, chat_id=5003, chat_type="private", text="/start")
    with patch("main.THREAD_BOARDS", {"thread"}), patch("main.spawn_task"):
        await main.cmd_start(m_cd, state=AsyncMock(), board_id="thread", stream="ru")
    assert m_cd.answer.called
    assert "Подожди" in m_cd.answer.call_args[0][0]


def test_rob_rescue_prices_and_help_text_and_currency():
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "(800 ₪)" not in src
    assert "(400 ₪)" not in src
    assert "foil_price = BASE_SHOP_PRICES['tinfoil']" in src
    assert "knife_price = BASE_SHOP_PRICES['knife']" in src
    assert "48 000 руб." not in src
    assert "format_table(top_rich, ' ₽')" not in src

    assert main.BASE_SHOP_PRICES["tinfoil"] == 450
    assert main.BASE_SHOP_PRICES["knife"] == 300

    ru_econ = help_text.HELP_HUB_PAGES_RU["economy"]
    assert "+100 ₪" in ru_econ and "+75 ₪" not in ru_econ
    assert "50..100,000 ₪" in ru_econ
    assert "+150..850 ₪" in help_text.HELP_HUB_PAGES_RU["chat"]
    assert "-75..-320 ₪" in help_text.HELP_HUB_PAGES_RU["chat"]
    assert "+12.0 ₽" not in help_text.HELP_HUB_PAGES_RU["chat"]
    assert "только для админов" in help_text.HELP_HUB_PAGES_RU["chat"]
    assert "admin only" in help_text.HELP_HUB_PAGES_EN["chat"]
    assert "管理者専用" in help_text.HELP_HUB_PAGES_JP["chat"]
    assert "рулетку случайных событий" in help_text.HELP_HUB_PAGES_RU["media"]
    assert "/roll100" in help_text.HELP_HUB_PAGES_RU["media"]
    assert "PvP Дайс-дуэль" in help_text.HELP_HUB_PAGES_RU["media"]
    assert "+12.0 RUB" not in help_text.HELP_HUB_PAGES_EN["chat"]
    assert "+12 RUB" not in help_text.HELP_HUB_PAGES_JP["chat"]
