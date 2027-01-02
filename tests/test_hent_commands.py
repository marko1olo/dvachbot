# -*- coding: utf-8 -*-
import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import F
from aiogram.types import Chat, Message, User

import japanese_translator as jt
import main
import site_tgach.main as site_main
from main import (
    _ANIME_CMDS_PATTERN,
    _ANIME_KEYS_SORTED,
    _INLINE_MEDIA_CMDS,
    _INLINE_POPULAR_CMDS,
    ANIME_COMMAND_MAP,
    RE_ANIME_STACK,
    StackedAnimeHandler,
    get_quick_menu_keyboard,
    handle_quick_menu_click,
)


EXPECTED_ADULT_AND_ANIME_KEYS = {
    "fap", "hent", "hentai", "hentay", "nsfw", "ecchi", "ero", "lewd",
    "neko", "hneko", "неко",
    "yuri", "юри",
    "ahegao", "ахегао",
    "oppai", "оппай", "boobs", "сиськи", "paizuri",
    "ass", "жопа", "thigh", "чулки", "pantsu", "панцу",
    "maid", "горничная", "bikini", "бикини",
    "milf", "милфа",
    "trap", "трап", "femboy", "фембой",
    "succubus", "суккуб",
    "gatari", "monogatari",
    "furry", "furri", "фурри",
    "waifu", "вайфу", "art", "арт", "animepic", "анимепик",
}

from help_text import FURROLOLI_COMMAND_ALIASES

FORBIDDEN_MINOR_KEYS = tuple(dict.fromkeys((
    "loli", "lolicon", "lolis", "lol1", "lolico",
    "лоли", "лоликон", "дщдш", "дщдшсщт",
    *FURROLOLI_COMMAND_ALIASES,
)))


def test_anime_keys_ordering_and_sync():
    """Ensure longer command variants sort first, minor keys stay banned, and bot/site maps stay synced."""
    assert _ANIME_KEYS_SORTED.index("hentai") < _ANIME_KEYS_SORTED.index("hent")
    assert _ANIME_KEYS_SORTED.index("monogatari") < _ANIME_KEYS_SORTED.index("gatari")

    main_keys = {k.lower() for k in ANIME_COMMAND_MAP}
    site_keys = {k.lower() for k in site_main.ANIME_COMMAND_MAP}
    assert (main_keys - set(FORBIDDEN_MINOR_KEYS)) == site_keys
    assert EXPECTED_ADULT_AND_ANIME_KEYS.issubset(main_keys)

    for removed in FORBIDDEN_MINOR_KEYS:
        assert removed not in site_keys
    assert "loli" in _ANIME_KEYS_SORTED
    assert _ANIME_KEYS_SORTED.index("lolicon") < _ANIME_KEYS_SORTED.index("loli")
    assert _ANIME_KEYS_SORTED.index("лоликон") < _ANIME_KEYS_SORTED.index("лоли")

    # site_tgach/main.py must map fap/hent/hentai/hentay to NSFW (not SFW get_random_anime_image)
    for nsfw_alias in ("fap", "hent", "hentai", "hentay", "nsfw", "ecchi", "ero", "lewd"):
        assert site_main.ANIME_COMMAND_MAP[nsfw_alias] is jt.get_nsfw_anime_image
        assert ANIME_COMMAND_MAP[nsfw_alias] is jt.get_nsfw_anime_image

    assert site_main.ANIME_COMMAND_MAP["neko"] is jt.get_neko_nsfw_image
    assert site_main.ANIME_COMMAND_MAP["yuri"] is jt.get_yuri_image
    assert site_main.ANIME_COMMAND_MAP["ahegao"] is jt.get_ahegao_image
    assert site_main.ANIME_COMMAND_MAP["oppai"] is jt.get_oppai_image
    assert site_main.ANIME_COMMAND_MAP["ass"] is jt.get_ass_thigh_image
    assert site_main.ANIME_COMMAND_MAP["maid"] is jt.get_maid_bikini_image
    assert site_main.ANIME_COMMAND_MAP["milf"] is jt.get_milf_image
    assert site_main.ANIME_COMMAND_MAP["femboy"] is jt.get_femboy_image
    assert site_main.ANIME_COMMAND_MAP["succubus"] is jt.get_succubus_image


@pytest.mark.parametrize(
    "text,expected_cmd,expected_count,expected_caption",
    [
        ("/hent", "hent", 1, ""),
        ("/hent 5", "hent", 5, ""),
        ("/hent5", "hent", 5, ""),
        ("/hentai", "hentai", 1, ""),
        ("/hentai 5", "hentai", 5, ""),
        ("/hentai5", "hentai", 5, ""),
        ("/HENTAI", "HENTAI", 1, ""),
        ("/HENTAI 5", "HENTAI", 5, ""),
        ("/hentai@my_bot 5", "hentai", 5, ""),
        ("/hent@my_bot 5", "hent", 5, ""),
        ("/hentai 5 cool art", "hentai", 5, "cool art"),
        ("/hentai cool art", "hentai", 1, "cool art"),
        ("/hent 3 cool art", "hent", 3, "cool art"),
        ("/neko", "neko", 1, ""),
        ("/неко 3", "неко", 3, ""),
        ("/yuri 2", "yuri", 2, ""),
        ("/юри", "юри", 1, ""),
        ("/ahegao", "ahegao", 1, ""),
        ("/oppai 4", "oppai", 4, ""),
        ("/сиськи 2", "сиськи", 2, ""),
        ("/ass 3", "ass", 3, ""),
        ("/чулки", "чулки", 1, ""),
        ("/maid 2", "maid", 2, ""),
        ("/бикини", "бикини", 1, ""),
        ("/milf", "milf", 1, ""),
        ("/femboy 2", "femboy", 2, ""),
        ("/трап", "трап", 1, ""),
        ("/succubus", "succubus", 1, ""),
        ("/nsfw 5", "nsfw", 5, ""),
        ("/lolicon 5", "lolicon", 5, ""),
        ("/loli 5", "loli", 5, ""),
        ("/лоликон 2", "лоликон", 2, ""),
    ],
)
def test_main_anime_stack_matching_and_caption(text, expected_cmd, expected_count, expected_caption):
    matches = RE_ANIME_STACK.findall(text)
    assert matches, f"Failed to match command in {text!r}"
    cmd_name, num1, num2 = matches[0]
    count = int(num1 or num2 or 1)

    assert cmd_name.lower() == expected_cmd.lower()
    assert count == expected_count

    caption = RE_ANIME_STACK.sub("", text).strip()
    assert caption == expected_caption, f"Expected caption {expected_caption!r}, got {caption!r}"


@pytest.mark.parametrize(
    "text,expected_cmd,expected_count,expected_caption",
    [
        ("/hentai 5", "hentai", 5, ""),
        ("/hent 5", "hent", 5, ""),
        ("/hentai@bot 5", "hentai", 5, ""),
        ("/hentai 5 web post", "hentai", 5, "web post"),
        ("/neko 3", "neko", 3, ""),
        ("/yuri 2", "yuri", 2, ""),
        ("/oppai 4", "oppai", 4, ""),
        ("/femboy", "femboy", 1, ""),
    ],
)
def test_site_tgach_anime_stack(text, expected_cmd, expected_count, expected_caption):
    matches = site_main.RE_ANIME_STACK.findall(text)
    assert matches, f"Failed to match command in site_tgach for {text!r}"
    cmd_name, num1, num2 = matches[0]
    count = int(num1 or num2 or 1)

    assert cmd_name.lower() == expected_cmd.lower()
    assert count == expected_count

    caption = site_main.RE_ANIME_STACK.sub("", text).strip()
    assert caption == expected_caption


@pytest.mark.parametrize(
    "text,should_match",
    [
        ("/hent", True),
        ("/hent 5", True),
        ("/hentai", True),
        ("/hentai 5", True),
        ("/HENTAI", True),
        ("/HENTAI 5", True),
        ("/hentai@bot 5", True),
        ("/hent@bot 5", True),
        ("/neko", True),
        ("/неко 2", True),
        ("/yuri", True),
        ("/oppai 3", True),
        ("/femboy", True),
        ("/hentaicool", False),
        ("just a message", False),
    ],
)
def test_aiogram_filter_routing(text, should_match):
    filter_obj = F.text.regexp(rf"(?i)^/({_ANIME_CMDS_PATTERN})(?:@\w+)?(?=\s|\d|$)")
    msg = MagicMock(text=text)
    res = bool(filter_obj.resolve(msg))
    assert res == should_match, f"Routing check failed for {text!r}, got {res}, expected {should_match}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,expected_callback_name",
    [
        ("/nsfw on", "cmd_nsfw"),
        ("/nsfw off", "cmd_nsfw"),
        ("/nsfw enable", "cmd_nsfw"),
        ("/nsfw disable", "cmd_nsfw"),
        ("/nsfw 1", "cmd_nsfw"),
        ("/nsfw 0", "cmd_nsfw"),
        ("/nsfw вкл", "cmd_nsfw"),
        ("/nsfw выкл", "cmd_nsfw"),
        ("/nsfw status", "cmd_nsfw"),
        ("/NSFW on", "cmd_nsfw"),
        ("/nsfw@dvach_chatbot off", "cmd_nsfw"),
        ("/nsfw", "handle_stacked_anime_commands"),
        ("/nsfw 5", "handle_stacked_anime_commands"),
        ("/nsfw5", "handle_stacked_anime_commands"),
    ],
)
async def test_nsfw_dispatcher_priority_no_collision(text, expected_callback_name):
    """Settings commands (/nsfw on/off/status/...) must hit cmd_nsfw before stacked anime fetcher."""
    user = User(id=123456, is_bot=False, first_name="Anon", username="test_anon")
    chat = Chat(id=123456, type="private")
    mock_bot = MagicMock()
    mock_bot.id = 777
    mock_bot.me = AsyncMock(return_value=User(id=777, is_bot=True, first_name="Dvach", username="dvach_chatbot"))
    msg = Message.model_construct(
        message_id=10,
        date=datetime.now(),
        chat=chat,
        from_user=user,
        text=text,
    )

    matched_name = None
    for handler in main.dp.message.handlers:
        res, _ = await handler.check(msg, bot=mock_bot, event_from_user=user, event_chat=chat)
        if res:
            matched_name = getattr(handler.callback, "__name__", None)
            break

    assert matched_name == expected_callback_name, f"{text!r} routed to {matched_name!r}, expected {expected_callback_name!r}"


@pytest.mark.asyncio
async def test_cmd_nsfw_toggles_setting_and_reports_status():
    uid = 55443322
    main.board_data["b"].setdefault("user_settings", {})[uid] = {
        "nsfw": False, "hide": set(), "disable_ai_roasts": False, "hide_ai_slop": False,
    }

    with patch.object(main, "update_user_settings_db", new=AsyncMock()), \
         patch.object(main, "spawn_task", side_effect=lambda coro: coro.close()):
        msg_on = MagicMock(text="/nsfw on", caption=None, from_user=SimpleNamespace(id=uid), answer=AsyncMock())
        await main.cmd_nsfw(msg_on, board_id="b", stream="ru")
        assert main.board_data["b"]["user_settings"][uid]["nsfw"] is True

        msg_status = MagicMock(text="/nsfw status", caption=None, from_user=SimpleNamespace(id=uid), answer=AsyncMock())
        await main.cmd_nsfw(msg_status, board_id="b", stream="ru")
        assert "ON" in msg_status.answer.call_args.args[0]

        msg_off = MagicMock(text="/nsfw off", caption=None, from_user=SimpleNamespace(id=uid), answer=AsyncMock())
        await main.cmd_nsfw(msg_off, board_id="b", stream="ru")
        assert main.board_data["b"]["user_settings"][uid]["nsfw"] is False


@pytest.mark.asyncio
async def test_inline_autocomplete_and_loli_restored():
    assert "loli" in ANIME_COMMAND_MAP
    for expected_inline in ("neko", "yuri", "oppai", "ahegao", "ass", "maid", "milf", "femboy"):
        assert expected_inline in _INLINE_MEDIA_CMDS


@pytest.mark.asyncio
async def test_quick_menu_hent_and_neko_buttons_and_callbacks():
    for lang in ("ru", "en", "jp"):
        kb = get_quick_menu_keyboard("b", stream=lang)
        cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert "menu_hent" in cbs
        assert "menu_neko" in cbs
        assert "menu_loli" in cbs

    b_entry = main.board_data["b"]
    b_entry.setdefault("users", {"active": set(), "banned": set()})
    b_entry.setdefault("mutes", {})
    b_entry.setdefault("shadow_mutes", {})
    b_entry.setdefault("user_settings", {})
    uid = 998811
    main.user_hourly_image_count[uid] = 0
    main.user_hourly_image_reset[uid] = time.time()

    for action, expected_fn in (("hent", jt.get_nsfw_anime_image), ("neko", jt.get_neko_nsfw_image)):
        cb = MagicMock()
        cb.data = f"menu_{action}"
        cb.from_user = SimpleNamespace(id=uid)
        cb.bot = AsyncMock()
        cb.message = MagicMock()
        cb.message.chat = SimpleNamespace(id=uid)
        search_msg = AsyncMock()
        cb.message.answer = AsyncMock(return_value=search_msg)
        cb.answer = AsyncMock()
        state = AsyncMock()

        captured_fetchers = []

        async def fake_collect(fetchers, *args, **kwargs):
            captured_fetchers.extend(fetchers)
            return [(b"\xff\xd8\xff\xe0img", "photo", "jpg")]

        with patch("main._collect_stacked_anime_downloads", side_effect=fake_collect), \
             patch("main.process_new_post", new=AsyncMock(return_value=101)) as mock_post:
            await handle_quick_menu_click(cb, state=state, board_id="b", stream=lang)

        assert captured_fetchers and all(fn is expected_fn for fn in captured_fetchers)
        mock_post.assert_awaited_once()
        search_msg.delete.assert_awaited_once()
        # Follow-up message with [🔥 Ещё хентая] and [🐱 Нэко / Вайфу] buttons
        assert cb.message.answer.await_count >= 2
        follow_kb = cb.message.answer.call_args_list[-1].kwargs["reply_markup"]
        follow_cbs = [btn.callback_data for row in follow_kb.inline_keyboard for btn in row]
        assert "menu_hent" in follow_cbs and "menu_neko" in follow_cbs


def test_stacked_anime_handler_canonical_map_covers_adult_categories():
    msg = MagicMock(text="/neko /yuri /oppai /ahegao /ass /maid /milf /femboy /succubus /waifu")
    msg.from_user = SimpleNamespace(id=12345)
    main.board_data["b"].setdefault("anime_strict_limits", set())
    main.board_data["b"].setdefault("anime_daily_tracker", {})
    handler = StackedAnimeHandler(msg, "b", "ru")
    tasks, counts = handler._build_fetcher_tasks()
    assert len(tasks) == 10
    assert counts["fap"] == 9
    assert counts["waifu"] == 1


class _FakeResp:
    def __init__(self, status: int, payload=None, headers=None, url: str = "https://example.com"):
        self.status = status
        self._payload = payload
        self.headers = headers or {}
        self.url = url

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self._payload

    async def read(self):
        if isinstance(self._payload, (bytes, bytearray)):
            return bytes(self._payload)
        return json.dumps(self._payload).encode("utf-8")


class _FakeSess:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, params=None, headers=None, **kwargs):
        self.calls.append((url, dict(params or {}), dict(headers or {}), kwargs))
        return self._handler(url, params or {}, headers or {}, kwargs)


def test_dead_waifu_dns_hosts_removed_from_translator():
    assert not hasattr(jt, "fetch_waifu_im")
    assert not hasattr(jt, "fetch_waifu_pics")


@pytest.mark.asyncio
async def test_fetch_from_e621_supports_new_list_files_schema_and_blocks_minors():
    new_e621_payload = [
        {
            "created_at": "2026-01-01T00:00:00.000-05:00",
            "tags": {"general": ["anthro", "female", "cub"]},
            "files": {"meta": {"ext": "jpg", "md5": "badcub"}, "original": {"url": "https://static1.e621.net/badcub.jpg"}},
        },
        {
            "created_at": "2010-01-01T00:00:00.000-05:00",
            "tags": {"general": ["anthro", "female"]},
            "files": {"meta": {"ext": "jpg", "md5": "old2010"}, "original": {"url": "https://static1.e621.net/old2010.jpg"}},
        },
        {
            "created_at": "2026-05-01T00:00:00.000-05:00",
            "tags": {"general": ["anthro", "female", "solo"]},
            "files": {"meta": {"ext": "jpg", "md5": "goodfurry1"}, "original": {"url": "https://static1.e621.net/goodfurry1.jpg"}},
        },
    ]
    sess = _FakeSess(lambda url, params, headers, kwargs: _FakeResp(200, new_e621_payload))
    with patch("japanese_translator.record_served_image"), \
         patch("japanese_translator.is_image_recent", return_value=False):
        res = await jt._fetch_from_e621(sess, {}, tags="rating:q anthro female")
    assert res == "https://static1.e621.net/goodfurry1.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fetcher_name",
    [
        "get_neko_nsfw_image",
        "get_yuri_image",
        "get_ahegao_image",
        "get_oppai_image",
        "get_ass_thigh_image",
        "get_maid_bikini_image",
        "get_milf_image",
        "get_femboy_image",
        "get_succubus_image",
        "get_furry_image",
    ],
)
async def test_themed_nsfw_fetchers_enforce_safety_age_and_dedup(fetcher_name):
    def handler(url, params, headers, kwargs):
        if "nekobot.xyz" in url:
            return _FakeResp(200, {"success": True, "message": f"https://cdn.nekobot.xyz/test/{fetcher_name}.jpg"})
        if "yande.re" in url or "konachan.com" in url:
            return _FakeResp(200, [
                {"sample_url": "https://img.example/minor.jpg", "tags": "loli", "created_at": 1750000000, "md5": "m1"},
                {"sample_url": "https://img.example/old.jpg", "tags": "1girl", "created_at": 1262304000, "md5": "o1"},
                {"sample_url": "https://img.example/vid.webm", "tags": "1girl", "created_at": 1750000000, "md5": "w1"},
                {"sample_url": f"https://img.example/{fetcher_name}_ok.jpg", "tags": "1girl", "created_at": 1750000000, "md5": f"h_{fetcher_name}"},
            ])
        if "danbooru.donmai.us" in url or "aibooru.online" in url:
            return _FakeResp(200, [
                {"file_url": "https://img.example/minor.jpg", "tag_string": "shota", "created_at": "2025-01-01", "md5": "m2"},
                {"file_url": f"https://img.example/{fetcher_name}_booru.png", "tag_string": "1girl 1boy", "created_at": "2025-01-01", "md5": f"hb_{fetcher_name}"},
            ])
        if "gelbooru.com" in url:
            return _FakeResp(200, {"post": [
                {"file_url": f"https://img.example/{fetcher_name}_gel.jpg", "tags": "1girl 1boy", "created_at": "2025-01-01", "md5": f"hg_{fetcher_name}"},
            ]})
        if "e621.net" in url:
            return _FakeResp(200, [
                {
                    "created_at": "2025-01-01T00:00:00Z",
                    "tags": {"general": ["anthro", "female"]},
                    "files": {"meta": {"ext": "jpg", "md5": f"he_{fetcher_name}"}, "original": {"url": f"https://static1.e621.net/{fetcher_name}.jpg"}},
                }
            ])
        return _FakeResp(404, {})

    sess = _FakeSess(handler)
    with patch("aiohttp.ClientSession", return_value=sess), \
         patch("japanese_translator.is_image_recent", return_value=False), \
         patch("japanese_translator.record_served_image"):
        res = await getattr(jt, fetcher_name)()

    assert isinstance(res, str) and res.startswith("https://")
    assert "minor" not in res and "old" not in res and not res.endswith(".webm")
    # Femboy queries must NEVER send -1boy on aibooru/gelbooru
    if fetcher_name == "get_femboy_image":
        for call_url, call_params, _, _ in sess.calls:
            if "aibooru" in call_url or "gelbooru" in call_url:
                assert "-1boy" not in call_params.get("tags", "")


@pytest.mark.asyncio
async def test_fetch_image_from_apis_defers_record_for_race_losers():
    """Winning API records served URL once; slower losing candidates do not burn dedup slots."""
    recorded = []

    async def fast_winner(session, headers, proxy=None):
        await asyncio.sleep(0.01)
        jt._commit_or_defer_served(url="https://cdn.example/winner.jpg", content_hash="h_win")
        return "https://cdn.example/winner.jpg"

    async def slow_loser(session, headers, proxy=None):
        jt._commit_or_defer_served(url="https://cdn.example/loser.jpg", content_hash="h_lose")
        await asyncio.sleep(0.20)
        return "https://cdn.example/loser.jpg"

    with patch("japanese_translator.record_served_image", side_effect=lambda url="", content_hash="", category="anime": recorded.append((url, content_hash))):
        winner = await jt._fetch_image_from_apis(
            [
                {"source": "fast", "fetch_func": fast_winner, "params": {}},
                {"source": "slow", "fetch_func": slow_loser, "params": {}},
            ],
            "fail",
        )

    assert winner == "https://cdn.example/winner.jpg"
    assert recorded == [("https://cdn.example/winner.jpg", "h_win")]


def test_extract_booru_post_url_sample_and_webm_rescue():
    # Huge PNG prefers fast sample JPG
    big_png_post = {
        "file_url": "https://img.example/huge.png",
        "large_file_url": "https://img.example/sample-huge.jpg",
        "file_size": 5_500_000,
    }
    assert jt._extract_booru_post_url(big_png_post, "danbooru") == "https://img.example/sample-huge.jpg"

    # Unsupported .webm with valid sample_url rescues preview image instead of dropping
    webm_post = {
        "file_url": "https://img.example/clip.webm",
        "sample": 1,
        "sample_url": "https://img.example/sample-clip.jpg",
    }
    assert jt._extract_booru_post_url(webm_post, "gelbooru") == "https://img.example/sample-clip.jpg"

    # Animations keep file_url intact even when sample exists
    gif_post = {
        "file_url": "https://img.example/anim.gif",
        "large_file_url": "https://img.example/still.jpg",
    }
    assert jt._extract_booru_post_url(gif_post, "danbooru") == "https://img.example/anim.gif"


@pytest.mark.asyncio
async def test_fetch_from_e621_v2_sample_jpg_for_large_png():
    payload = [
        {
            "created_at": "2026-06-01T00:00:00.000-05:00",
            "tags": {"general": ["anthro", "female"]},
            "files": {
                "meta": {"ext": "png", "md5": "e621bigpng"},
                "original": {"url": "https://static1.e621.net/big.png", "size": 4_200_000},
                "sample": {"width": 850, "height": 1100, "jpg": "https://static1.e621.net/sample/big.jpg"},
            },
        }
    ]
    sess = _FakeSess(lambda url, params, headers, kwargs: _FakeResp(200, payload))
    with patch("japanese_translator.record_served_image"), \
         patch("japanese_translator.is_image_recent", return_value=False):
        res = await jt._fetch_from_e621(sess, {}, tags="rating:s anthro female")
    assert res == "https://static1.e621.net/sample/big.jpg"


@pytest.mark.asyncio
async def test_media_utils_uses_bot_ua_with_referer_and_browser_fallback():
    import media_utils

    seen_headers = []

    class FakeDlResp:
        def __init__(self, status, ct, body):
            self.status = status
            self.headers = {"Content-Type": ct}
            self._body = body
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def read(self): return self._body

    class FakeDlSession:
        def __init__(self, *args, **kwargs):
            self.closed = False
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def get(self, url, **kwargs):
            seen_headers.append(dict(kwargs.get("headers") or {}))
            if len(seen_headers) == 1:
                return FakeDlResp(403, "text/html", b"Forbidden")
            return FakeDlResp(200, "image/jpeg", b"\xff\xd8\xff\xe0VALID_JPG")

    with patch("media_utils.get_dynamic_proxy_url", return_value=None), \
         patch("aiohttp.ClientSession", return_value=FakeDlSession()):
        res = await media_utils._download_image_with_proxy("https://cdn.donmai.us/sample/abc.jpg", timeout=5)

    assert res == (b"\xff\xd8\xff\xe0VALID_JPG", len(b"\xff\xd8\xff\xe0VALID_JPG"))
    assert len(seen_headers) == 2
    assert "DvachBot/2.0" in seen_headers[0]["User-Agent"]
    assert seen_headers[0]["Referer"] == "https://danbooru.donmai.us/"
    assert "Mozilla/5.0" in seen_headers[1]["User-Agent"]


@pytest.mark.asyncio
async def test_prepare_gif_for_media_group_fallback_to_jpeg():
    import io
    from PIL import Image
    import media_utils

    buf = io.BytesIO()
    img = Image.new("RGB", (64, 64), (255, 80, 120))
    img.save(buf, format="GIF")
    gif_bytes = buf.getvalue()

    with patch("shutil.which", return_value=None):
        out_bytes, mtype, ext = await media_utils.prepare_gif_for_media_group(gif_bytes)

    assert mtype == "photo"
    assert ext == "jpg"
    assert out_bytes[:3] == b"\xff\xd8\xff"


def test_extract_booru_post_url_caps_giant_mp4():
    huge_mp4 = {
        "file_url": "https://cdn.donmai.us/original/big.mp4",
        "large_file_url": "https://cdn.donmai.us/sample/sample-big.jpg",
        "file_size": 25_000_000,
    }
    assert jt._extract_booru_post_url(huge_mp4, "danbooru") == "https://cdn.donmai.us/sample/sample-big.jpg"


@pytest.mark.asyncio
async def test_stacked_anime_bonus_drop_downloads_hotlink_protected_urls():
    from aiogram.types import BufferedInputFile

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=123456)
    msg.chat = SimpleNamespace(id=-1001)
    msg.delete = AsyncMock()
    msg.bot = AsyncMock()
    working_msg = AsyncMock(message_id=10)
    msg.bot.send_message = AsyncMock(return_value=working_msg)
    msg.bot.send_media_group = AsyncMock()

    mock_fetch = AsyncMock(return_value="https://example.com/1.jpg")
    dl_rows = [
        (0, "https://img4.gelbooru.com/images/a.jpg", (b"\xff\xd8\xff\xe0A", 5)),
        (1, "https://img4.gelbooru.com/images/b.png", (b"\x89PNG\r\n\x1a\nB", 9)),
    ]
    with patch.object(main, "check_anime_cmd_cooldown", new_callable=AsyncMock, return_value=True), \
         patch.object(main, "_collect_stacked_anime_downloads", new_callable=AsyncMock, return_value=[(b"\xff\xd8\xff\xe0img", "photo", "jpg")]), \
         patch.object(main, "_prepare_anime_content", return_value={"type": "photo", "image_bytes": b"\xff\xd8\xff\xe0img"}), \
         patch.object(main, "_publish_anime_post", new_callable=AsyncMock), \
         patch.object(main, "get_event_anime_images", new_callable=AsyncMock, return_value=["https://img4.gelbooru.com/images/a.jpg", "https://img4.gelbooru.com/images/b.png"]), \
         patch.object(main, "_run_bounded_anime_downloads", new_callable=AsyncMock, return_value=dl_rows), \
         patch.object(main, "_resize_image_if_needed", side_effect=lambda b: b), \
         patch.object(main.random, "random", return_value=0.01):
        await main._process_stacked_anime_command(msg, "b", [mock_fetch], "", "ru", is_loli=False)

    msg.bot.send_media_group.assert_awaited_once()
    sent_media = msg.bot.send_media_group.call_args.kwargs["media"]
    assert len(sent_media) == 2
    assert all(isinstance(item.media, BufferedInputFile) for item in sent_media)


@pytest.mark.asyncio
async def test_stacked_anime_b_and_sex_cap_20_and_exact_count_preservation():
    for board in ("b", "sex"):
        msg = MagicMock(text="/neko 7 /oppai 8 тестовый пак")
        msg.from_user = SimpleNamespace(id=777111)
        b_entry = main.board_data[board]
        b_entry.setdefault("anime_strict_limits", set())
        b_entry.setdefault("anime_daily_tracker", {})
        handler = StackedAnimeHandler(msg, board, "ru")
        assert handler.max_images_for_board >= 20
        assert handler._calculate_requested_count() == 15
        tasks, counts = handler._build_fetcher_tasks()
        assert len(tasks) == 15
        assert counts["fap"] == 15
        assert handler._generate_caption(counts) == "тестовый пак"

    msg_other = MagicMock(text="/neko 7 /oppai 8")
    msg_other.from_user = SimpleNamespace(id=777111)
    a_entry = main.board_data["a"]
    a_entry.setdefault("anime_strict_limits", set())
    a_entry.setdefault("anime_daily_tracker", {})
    handler_a = StackedAnimeHandler(msg_other, "a", "ru")
    assert handler_a.max_images_for_board == 10
    tasks_a, _ = handler_a._build_fetcher_tasks()
    assert len(tasks_a) == 10


@pytest.mark.asyncio
async def test_stacked_anime_multi_album_splits_over_10_and_notifies_once():
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=554433)
    msg.chat = SimpleNamespace(id=-10099)
    msg.delete = AsyncMock()
    msg.bot = AsyncMock()
    working_msg = AsyncMock(message_id=20)
    status_msg = AsyncMock(message_id=21)
    msg.bot.send_message = AsyncMock(side_effect=[working_msg, status_msg])
    sex_entry = main.board_data["sex"]
    sex_entry.setdefault("users", {"active": set(), "banned": set()})
    sex_entry.setdefault("mutes", {})
    sex_entry.setdefault("shadow_mutes", {})

    downloads_15 = [(b"\xff\xd8\xff\xe0img_" + bytes([i]), "photo", "jpg") for i in range(15)]
    fetchers = [AsyncMock(return_value="https://example.com/1.jpg")] * 15
    published_calls = []

    async def fake_process_post(params):
        published_calls.append(params)
        return 900 + len(published_calls)

    with patch.object(main, "check_anime_cmd_cooldown", new_callable=AsyncMock, return_value=True), \
         patch.object(main, "_collect_stacked_anime_downloads", new_callable=AsyncMock, return_value=downloads_15), \
         patch.object(main, "process_new_post", side_effect=fake_process_post), \
         patch.object(main.random, "random", return_value=0.99), \
         patch("main.spawn_task", side_effect=lambda coro, **kw: coro.close() if hasattr(coro, "close") else None):
        await main._process_stacked_anime_command(msg, "sex", fetchers, "<i>мой микс</i>", "ru", is_loli=False)

    assert len(published_calls) == 2
    assert len(published_calls[0].content["media"]) == 10
    assert published_calls[0].content["caption"] == "<i>мой микс</i>"
    assert len(published_calls[1].content["media"]) == 5
    assert "(2/2)" in published_calls[1].content["caption"]
    assert published_calls[1].content["is_nsfw"] is True
    assert published_calls[1].content["is_system_message"] is True
    # Only one aggregate (+15) notification message sent after chunks
    assert msg.bot.send_message.await_count == 2
    assert "(+15)" in msg.bot.send_message.await_args_list[1].kwargs["text"]


@pytest.mark.asyncio
async def test_sex_board_gets_nsfw_bonus_waifu_drop_and_b_respects_nsfw_spoiler():
    bot = AsyncMock()
    dl_rows = [
        (0, "https://img4.gelbooru.com/images/1.jpg", (b"\xff\xd8\xff\xe01", 4)),
        (1, "https://img4.gelbooru.com/images/2.jpg", (b"\xff\xd8\xff\xe02", 4)),
    ]
    with patch.object(main, "get_event_anime_images", new_callable=AsyncMock, return_value=["https://img4.gelbooru.com/images/1.jpg", "https://img4.gelbooru.com/images/2.jpg"]) as mock_ev, \
         patch.object(main, "_run_bounded_anime_downloads", new_callable=AsyncMock, return_value=dl_rows), \
         patch.object(main, "_resize_image_if_needed", side_effect=lambda b: b), \
         patch.object(main.random, "random", return_value=0.05):
        await main._maybe_send_waifu_bonus_drop(bot, 12345, "sex", 999, is_loli=False)

    mock_ev.assert_awaited_once_with(is_nsfw=True, is_loli=False, count=5)
    bot.send_media_group.assert_awaited_once()

    # On /b/ with /nsfw on enabled for user, bonus drop MUST mark has_spoiler=True
    bot_b = AsyncMock()
    main.board_data["b"].setdefault("user_settings", {})[999123] = {"nsfw": True}
    with patch.object(main, "get_event_anime_images", new_callable=AsyncMock, return_value=["https://img4.gelbooru.com/images/1.jpg", "https://img4.gelbooru.com/images/2.jpg"]), \
         patch.object(main, "_run_bounded_anime_downloads", new_callable=AsyncMock, return_value=dl_rows), \
         patch.object(main, "_resize_image_if_needed", side_effect=lambda b: b), \
         patch.object(main.random, "random", return_value=0.05):
        await main._maybe_send_waifu_bonus_drop(bot_b, 999123, "b", 999123, is_loli=False)

    sent_b_media = bot_b.send_media_group.await_args.kwargs["media"]
    assert all(m.has_spoiler is True for m in sent_b_media)


@pytest.mark.asyncio
async def test_18hub_menu_routes_and_inline_20_cap():
    for lang in ("ru", "en", "jp"):
        kb = get_quick_menu_keyboard("sex", stream=lang)
        cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert "menu_18hub" in cbs
        text_hub, hub_kb = main.build_18hub_menu("sex", lang=lang)
        assert "20" in text_hub
        hub_cbs = {btn.callback_data for row in hub_kb.inline_keyboard for btn in row}
        assert {"menu_hent5", "menu_hent10", "menu_neko5", "menu_loli5", "menu_oppai", "menu_ahegao", "menu_femboy", "menu_succubus", "menu_furrololi", "help:hentai", "menu_main"} <= hub_cbs
        assert "15" in text_hub

    assert set(main._QUICK_MENU_ANIME_ROUTES.keys()) >= {
        "menu_hent", "menu_hent5", "menu_hent10", "menu_neko", "menu_neko5",
        "menu_loli", "menu_loli5", "menu_yuri", "menu_oppai", "menu_ahegao",
        "menu_ass", "menu_maid", "menu_milf", "menu_femboy", "menu_succubus",
        "menu_furry", "menu_furrololi", "menu_waifu", "menu_gatari",
    }
    assert main._QUICK_MENU_ANIME_ROUTES["menu_furrololi"]["is_loli"] is True
    assert main._QUICK_MENU_ANIME_ROUTES["menu_furrololi"]["is_nsfw"] is True
    assert "furrololi" in main._INLINE_MEDIA_CMDS
    assert any(cmd == "furrololi" for cmd, _desc in main._INLINE_POPULAR_CMDS)

    inline_q = MagicMock()
    inline_q.query = "/fap20"
    inline_q.answer = AsyncMock()
    await main.handle_inline_query(inline_q)
    answered_results = inline_q.answer.await_args.args[0]
    assert answered_results[0].input_message_content.message_text == "/fap 20"


@pytest.mark.asyncio
async def test_aibooru_respects_tag_limit_and_filters_client_side():
    seen_params = []

    def handler(url, params, headers, kwargs):
        seen_params.append(dict(params))
        return _FakeResp(
            200,
            [
                {
                    "tag_string": "1girl solo cat_ears gore",
                    "created_at": "2025-05-01T00:00:00Z",
                    "file_url": "https://aibooru.online/data/bad.jpg",
                    "md5": "badhash1",
                },
                {
                    "tag_string": "1girl solo cat_ears",
                    "created_at": "2025-05-01T00:00:00Z",
                    "media_asset": {
                        "variants": [
                            {"type": "sample", "url": "https://aibooru.online/data/sample/good.jpg"},
                            {"type": "original", "url": "https://aibooru.online/data/good.png"},
                        ]
                    },
                    "md5": "goodhash2",
                },
            ],
        )

    sess = _FakeSess(handler)
    with patch("japanese_translator.record_served_image"), \
         patch("japanese_translator.is_image_recent", return_value=False):
        res = await jt._fetch_from_booru_api(
            sess,
            {},
            booru_params=jt.BooruAPIParams(
                api_type="aibooru",
                base_tags="cat_ears",
                rating_tag="rating:explicit",
                apply_negative_tags=True,
            ),
        )

    assert len(seen_params[0]["tags"].split()) <= 3
    assert res == "https://aibooru.online/data/sample/good.jpg"


@pytest.mark.asyncio
async def test_furry_ecchi_explicit_multi_angle_and_gelbooru_not_self_blocked():
    seen_calls: list[tuple[str, dict]] = []

    def handler(url, params, headers, kwargs):
        seen_calls.append((url, dict(params or {})))
        return _FakeResp(404, {})

    sess = _FakeSess(handler)
    with patch("aiohttp.ClientSession", return_value=sess), \
         patch("japanese_translator.is_image_recent", return_value=False):
        await jt.get_furry_image()

    e621_queries = [p.get("tags", "") for u, p in seen_calls if "e621.net" in u]
    gb_queries = [p.get("tags", "") for u, p in seen_calls if "gelbooru.com" in u]
    db_queries = [p.get("tags", "") for u, p in seen_calls if "danbooru.donmai.us" in u]
    ai_queries = [p.get("tags", "") for u, p in seen_calls if "aibooru.online" in u]

    assert e621_queries, "e621 should be queried by get_furry_image"
    assert any("rating:e" in q for q in e621_queries)
    assert any("rating:q" in q for q in e621_queries)
    assert gb_queries and all("-furry" not in q for q in gb_queries)
    assert db_queries and all(len(q.split()) <= 2 and "furry_female" in q for q in db_queries)
    assert ai_queries and any("furry_female" in q for q in ai_queries)
    assert main._QUICK_MENU_ANIME_ROUTES["menu_furry"]["is_nsfw"] is True


@pytest.mark.asyncio
async def test_furry_loli_combo_command_fetches_and_routes():
    assert ANIME_COMMAND_MAP["furrololi"] is jt.get_furry_loli_image
    assert ANIME_COMMAND_MAP["lolifurry"] is jt.get_furry_loli_image
    assert ANIME_COMMAND_MAP["фуррилоли"] is jt.get_furry_loli_image

    seen_urls: list[str] = []

    def handler(url, params, headers, kwargs):
        seen_urls.append(url)
        if "gelbooru.com" in url:
            return _FakeResp(200, {"post": [
                {"file_url": "https://img.example/furry_loli_gb.jpg", "tags": "furry loli solo", "created_at": "2025-05-01", "md5": "fl_gb_1"},
            ]})
        return _FakeResp(404, {})

    sess = _FakeSess(handler)
    with patch("aiohttp.ClientSession", return_value=sess), \
         patch("japanese_translator.is_image_recent", return_value=False), \
         patch("japanese_translator.record_served_image"):
        res = await jt.get_furry_loli_image()
    assert res == "https://img.example/furry_loli_gb.jpg"
    assert any("gelbooru.com" in u for u in seen_urls)


def test_site_re_anime_stack_ignores_urls_and_matches_valid_stacks():
    from site_tgach import main as site_main

    assert site_main.RE_ANIME_STACK.findall("see https://example.com/art and foo/hent") == []
    matches = site_main.RE_ANIME_STACK.findall("/hent5 /neko 3 /furry")
    assert [m[0].lower() for m in matches] == ["hent", "neko", "furry"]


@pytest.mark.asyncio
async def test_furrololi_and_furelole_full_wiring():
    import help_text
    from main import _INLINE_MEDIA_CMDS, setup_bot_commands, get_help_keyboard, build_18hub_menu, _build_anime_followup_keyboard

    key_variants = ("furrololi", "фурелоле", "фурелоли", "фуррелоле", "fureloli", "furreloli", "furro_loli")
    for alias in FURROLOLI_COMMAND_ALIASES:
        assert ANIME_COMMAND_MAP[alias] is jt.get_furry_loli_image
        assert alias in _INLINE_MEDIA_CMDS
        assert help_text.get_help_hub_page(alias, lang="ru") == help_text.get_help_hub_page("hentai", lang="ru")

    for alias in key_variants:
        matches = RE_ANIME_STACK.findall(f"/{alias} 5")
        assert matches and matches[0][0].lower() == alias and (matches[0][1] or matches[0][2]) == "5"

        msg = MagicMock(text=f"/{alias} 4")
        msg.from_user = SimpleNamespace(id=54321)
        main.board_data["b"].setdefault("anime_strict_limits", set())
        main.board_data["b"].setdefault("anime_daily_tracker", {})
        handler = StackedAnimeHandler(msg, "b", "ru")
        tasks, counts = handler._build_fetcher_tasks()
        assert len(tasks) == 4
        assert counts == {"furrololi": 4}

    # Autocomplete menu includes /furrololi within exact 100-command cap (while /furry stays omitted)
    mock_bot = MagicMock()
    mock_bot.set_my_commands = AsyncMock(return_value=True)
    with patch("main.ADMIN_IDS", [111222]):
        await setup_bot_commands({"b": mock_bot})
    user_cmds = [c.command for c in mock_bot.set_my_commands.call_args_list[0].args[0]]
    assert len(user_cmds) == 100
    assert "furrololi" in user_cmds

    # Keyboards and routes expose furrololi/furry packs and strip numeric suffix for collage tags
    assert main._QUICK_MENU_ANIME_ROUTES["menu_furrololi5"]["count"] == 5
    assert main._QUICK_MENU_ANIME_ROUTES["menu_furrololi5"]["is_loli"] is True
    assert "menu_furrololi" in {b.callback_data for r in get_help_keyboard("hentai", "b", "ru").inline_keyboard for b in r}
    assert "menu_furrololi5" in {b.callback_data for r in build_18hub_menu("sex", lang="ru")[1].inline_keyboard for b in r}
    assert "menu_furrololi5" in {b.callback_data for r in _build_anime_followup_keyboard("ru").inline_keyboard for b in r}



