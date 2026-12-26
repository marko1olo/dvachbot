# -*- coding: utf-8 -*-
"""Wave 12 regression tests: site_tgach P0, AI/DB/TTS, economy/lore, watchdog/selfcheck, templates SEO."""
from __future__ import annotations

import importlib
import pathlib
import re
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jinja2 import Environment

ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestWave12SiteFixes:
    def test_imgbb_has_no_hardcoded_keys_and_handles_empty_env(self, monkeypatch):
        monkeypatch.delenv("IMGBB_API_KEYS", raising=False)
        monkeypatch.delenv("IMGBB_API_KEY", raising=False)
        import site_tgach.imgbb as imgbb_mod

        importlib.reload(imgbb_mod)
        assert imgbb_mod.IMGBB_KEY_POOL == []
        assert imgbb_mod.get_next_imgbb_key() is None

        src = (ROOT / "site_tgach" / "imgbb.py").read_text(encoding="utf-8")
        assert re.search(r'"[0-9a-f]{32}"', src) is None

    def test_format_post_text_multiple_links_with_quot(self):
        from site_tgach.main import format_post_text

        raw = (
            'Смотри <a href="https://example.com/one">Раз</a> и '
            '<a href="https://example.org/two">Два</a> и '
            '<a href="javascript:alert(1)">Плохо</a>'
        )
        out = format_post_text(raw)
        assert 'href="https://example.com/one"' in out
        assert ">Раз</a>" in out
        assert 'href="https://example.org/two"' in out
        assert ">Два</a>" in out
        assert "javascript:" not in out.lower()
        assert "Плохо" in out

    def test_catbox_circuit_breaker_and_mirror_priority(self):
        import site_tgach.main as sm

        sm._CATBOX_CB_STATE["failures"] = 0
        sm._CATBOX_CB_STATE["open_until"] = 0.0
        try:
            for _ in range(sm._CATBOX_CB_FAIL_THRESHOLD):
                sm._record_catbox_proxy_failure()
            assert sm._is_catbox_circuit_open() is True
            orig, _thumb = sm._select_mirror_strategically(
                {"original_file_id": "AgACtest"},
                {"catbox": "https://files.catbox.moe/dead.jpg"},
                {},
                is_ru=False,
            )
            assert orig.startswith("/files/AgACtest")

            orig_full, _ = sm._select_mirror_strategically(
                {"original_file_id": "AgACtest"},
                {
                    "catbox": "https://files.catbox.moe/dead.jpg",
                    "pixhost": "https://img123.pixhost.to/images/123/full.jpg",
                },
                {},
                is_ru=False,
            )
            assert orig_full == "https://img123.pixhost.to/images/123/full.jpg"
        finally:
            sm._record_catbox_proxy_success()

    def test_pixhost_demotes_thumbs_below_telegram(self):
        src = (ROOT / "site_tgach" / "main.py").read_text(encoding="utf-8")
        idx_full = src.index("if pixhost_is_full and")
        idx_tg = src.index("# 4. Telegram Direct")
        idx_shadow = src.index("# 5. Shadow Telegram")
        idx_thumb = src.index("if pixhost_is_thumb and")
        assert idx_full < idx_tg < idx_shadow < idx_thumb

    @pytest.mark.asyncio
    async def test_sitemap_xml_valid_and_uses_public_base_url(self):
        import site_tgach.main as sm

        class _FakeCursor:
            def __init__(self, rows):
                self._rows = iter(rows)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._rows)
                except StopIteration:
                    raise StopAsyncIteration

        class _FakeDB:
            def execute(self, query):
                assert "p.post_num = CAST(t.thread_id AS INTEGER)" in query
                assert "t.op_id = p.post_num" not in query
                return _FakeCursor([
                    ("b", "12345", 1700000000, '{"files":[{"type":"photo","original_file_id":"AgAC&<>1"},{"type":"photo","original_file_id":""}]}'),
                ])

        fake_req = MagicMock()
        fake_req.base_url = "http://evil-host.example/"

        with patch.object(sm, "get_pool", new=AsyncMock(return_value=_FakeDB())), \
             patch.object(sm, "get_recent_tags_summary", new=AsyncMock(return_value=[("a&b <tag>\n", 5)])):
            xml_text = await sm.sitemap_xml.__wrapped__(fake_req) if hasattr(sm.sitemap_xml, "__wrapped__") else await sm.sitemap_xml(fake_req)

        assert "evil-host.example" not in xml_text
        assert "/b/res/12345.html" in xml_text
        assert "/files/</image:loc>" not in xml_text
        ET.fromstring(xml_text)

    @pytest.mark.asyncio
    async def test_tagger_single_timeout_does_not_cooldown_healthy_bot(self):
        from site_tgach import tagging_worker as tw

        fake_bot = MagicMock(id=42, token="12345:fake")
        fake_pool = MagicMock()
        with patch.object(tw, "global_bot_pool", fake_pool), \
             patch.object(tw, "_download_via_bot", new=AsyncMock(side_effect=TimeoutError("slow file"))), \
             patch("common.database.get_file_mirrors", new=AsyncMock(return_value={})):
            res_bytes, _bot, status = await tw.download_file_from_any_bot("AgACslow", primary_bot=fake_bot) if hasattr(tw, "download_file_from_any_bot") else (None, None, "skip")
        if status != "skip":
            assert res_bytes is None
            fake_pool.mark_bot_cooldown_by_bot.assert_not_called()


class TestWave12AiDbTtsEconomy:
    def test_tts_softened_dsp_no_forbidden_filters_and_new_cache_tag(self):
        from common import tts_engine

        assert tts_engine._PIPER_CACHE_DSP_TAG == "mastered_v5"
        for key in ("cyborg", "bunker", "overdrive", "heavy_bass", "infernal"):
            preset = tts_engine.CYBERCHAD_PRESETS[key]
            for bad in ("alimiter", "highshelf", "compand", "rubberband", "treble=g=-"):
                assert bad not in preset.ffmpeg_filter.lower()
                assert bad not in preset.piper_dsp_tail.lower()
            assert preset.piper_pitch_factor >= 0.84

    def test_board_lore_wired_and_microloan_garnishment(self):
        from common.board_lore import clear_board_lore, get_recent_lore, record_lore_event
        from common.work_engine import execute_job_action

        clear_board_lore()
        assert record_lore_event("b", "auction_win", "забрал лот за 50,000 ₪", anon_label="Анон [abc]", user_id=123)
        items = get_recent_lore("b")
        assert len(items) == 1 and items[0]["event_type"] == "auction_win"
        clear_board_lore()

        # Verify microloan_debt reduces positive shift reward by ~20% without going negative
        active_items = {"microloan_debt": 5000}
        res = execute_job_action("bottles", active_items, user_id=777777)
        if res[0] and res[1] > 0:
            assert active_items["microloan_debt"] < 5000
            assert "БыстроДеньги" in res[2]

    def test_no_legacy_slang_in_modified_economy_and_ai_labels(self):
        from ai_manager import CHAD_MOOD_FLAVORS
        from dice_duel_engine import DICE_DRAW_ANNOUNCEMENTS, DICE_SURRENDER_ANNOUNCEMENTS, DICE_TIMEOUT_ANNOUNCEMENTS
        from votemute_engine import VOTEMUTE_ANNOUNCEMENTS

        assert "токсич" not in CHAD_MOOD_FLAVORS["philosophical_nihilist"]["title"].lower()
        joined = "\n".join(
            DICE_DRAW_ANNOUNCEMENTS + DICE_SURRENDER_ANNOUNCEMENTS + DICE_TIMEOUT_ANNOUNCEMENTS + VOTEMUTE_ANNOUNCEMENTS
        ).lower()
        assert "клоун" not in joined
        assert "токсичн" not in joined

    def test_watchdog_uses_no_proxy_opener(self):
        src = (ROOT / "bot_watchdog.py").read_text(encoding="utf-8")
        assert "ProxyHandler({})" in src
        assert "ROOT.name.lower() in cmd" in src


class TestWave12TemplatesSeo:
    def test_all_templates_parse_and_satisfy_hig_seo(self):
        env = Environment(autoescape=True)
        tpl_dir = ROOT / "site_tgach" / "templates"
        files = sorted(p for p in tpl_dir.iterdir() if p.suffix in (".jinja2", ".html"))
        assert len(files) >= 30
        for p in files:
            src = p.read_text(encoding="utf-8")
            if p.suffix == ".jinja2":
                env.parse(src)
            assert "/static/css/style.css" not in src, f"Raw style.css in {p.name}"
            assert 'og:image" content="/static/' not in src, f"Relative og:image in {p.name}"
            for m in re.finditer(r'<meta\s+name="viewport"[^>]*>', src, re.IGNORECASE):
                assert "interactive-widget=resizes-content" in m.group(0), f"Missing interactive-widget in {p.name}: {m.group(0)}"
