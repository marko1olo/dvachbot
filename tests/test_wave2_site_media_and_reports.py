import gzip
import hashlib
import io
import json
import re
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import site_tgach.catbox as catbox
import site_tgach.image_processing as img_proc
import site_tgach.main as site_main
import site_tgach.mirror_worker as mirror_mod
import site_tgach.tagging_worker as tag_mod
from common.bot_pool import MultiStreamBotPool

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_bare_pool() -> MultiStreamBotPool:
    pool = MultiStreamBotPool.__new__(MultiStreamBotPool)
    pool.iterators = {}
    pool.bots_map = {"ru": {}, "en": {}, "jp": {}}
    pool.all_bots = []
    pool._shared_bots = {}
    pool._loaded_streams = {"ru", "en", "jp"}
    pool.disabled_bot_ids = set()
    pool.cooldown_bots = {}
    pool._main_bot_id = None
    return pool


# ==============================================================================
# 1. TAGGING WORKER: "wrong file_id" & 12-bot fallback cap
# ==============================================================================
@pytest.mark.asyncio
async def test_tagging_worker_wrong_file_id_is_not_found():
    pool = _make_bare_pool()
    bot1 = MagicMock(id=101, token="101:tok")
    bot2 = MagicMock(id=102, token="102:tok")
    bot1.get_file = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: wrong file_id")
    )
    bot2.get_file = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: wrong file_id")
    )
    pool._shared_bots = {101: bot1, 102: bot2}
    pool.bots_map["ru"] = {101: bot1, 102: bot2}

    with (
        patch.object(tag_mod, "global_bot_pool", pool),
        patch("common.database.get_file_mirrors", AsyncMock(return_value={})),
    ):
        data, active_bot, status = await tag_mod.download_file_with_fallback(
            "dead_fid_underscore", primary_bot=None
        )

    assert data is None
    assert active_bot is None
    assert status == "not_found"


@pytest.mark.asyncio
async def test_tagging_worker_caps_pool_attempts_at_12():
    pool = _make_bare_pool()
    bots = {}
    calls = 0

    for i in range(20):
        bid = 500 + i
        b = MagicMock(id=bid, token=f"{bid}:tok")

        async def _fail_get_file(_fid):
            nonlocal calls
            calls += 1
            raise TelegramBadRequest(method=MagicMock(), message="Bad Request: wrong file_id")

        b.get_file = AsyncMock(side_effect=_fail_get_file)
        bots[bid] = b

    pool._shared_bots = dict(bots)
    pool.bots_map["ru"] = dict(bots)
    pool._main_bot_id = 500

    with (
        patch.object(tag_mod, "global_bot_pool", pool),
        patch("common.database.get_file_mirrors", AsyncMock(return_value={})),
    ):
        data, _, status = await tag_mod.download_file_with_fallback(
            "missing_owner_fid", primary_bot=None
        )

    assert data is None
    assert status == "not_found"
    assert calls == 12


# ==============================================================================
# 2. BOT POOL: 'en' -> 'ru' fallback when 'ru' is already in _loaded_streams
# ==============================================================================
def test_bot_pool_en_fallback_to_already_loaded_ru(monkeypatch):
    ru_bot = MagicMock(id=201, token="201:ru_tok")
    monkeypatch.setenv("UPLOAD_BOT_POOL_EN", "")
    monkeypatch.setenv("UPLOAD_BOT_POOL_RU", "")

    pool = MultiStreamBotPool.__new__(MultiStreamBotPool)
    pool.iterators = {}
    pool.bots_map = {"ru": {201: ru_bot}, "en": {}, "jp": {}}
    pool.all_bots = [ru_bot]
    pool._shared_bots = {201: ru_bot}
    pool._loaded_streams = {"ru"}
    pool.disabled_bot_ids = set()
    pool.cooldown_bots = {}
    pool._main_bot_id = None

    # 'en' has empty pool while 'ru' is ALREADY in _loaded_streams
    pool.init_stream("en")
    assert 201 in pool.bots_map["en"]
    assert "en" in pool.iterators
    got_id, got_bot = pool.get_next_bot("en")
    assert got_id == 201
    assert got_bot is ru_bot


def test_bot_pool_mark_bot_dead_en_pulls_already_loaded_ru():
    import itertools

    ru_bot = MagicMock(id=301, token="301:ru_tok")
    en_bot = MagicMock(id=302, token="302:en_tok")

    pool = MultiStreamBotPool.__new__(MultiStreamBotPool)
    pool.iterators = {
        "ru": itertools.cycle([(301, ru_bot)]),
        "en": itertools.cycle([(302, en_bot)]),
    }
    pool.bots_map = {"ru": {301: ru_bot}, "en": {302: en_bot}, "jp": {}}
    pool.all_bots = [ru_bot, en_bot]
    pool._shared_bots = {301: ru_bot, 302: en_bot}
    pool._loaded_streams = {"ru", "en"}
    pool.disabled_bot_ids = set()
    pool.cooldown_bots = {}
    pool._main_bot_id = None
    pool._dead_bots_cache_path = REPO_ROOT / "data" / "_unused_test_dead.json"

    pool.mark_bot_dead(302)
    assert 302 not in pool.bots_map["en"]
    assert 301 in pool.bots_map["en"]
    assert "en" in pool.iterators
    assert pool.get_next_bot("en") == (301, ru_bot)


# ==============================================================================
# 3. SITE_TGACH: tagging flag, socks proxy, dead channel, 503 upload fail, mirror queue
# ==============================================================================
def test_site_tagging_worker_flag_defaults_false_and_static_version_bumped():
    assert site_main.SITE_TAGGING_WORKER_ENABLED is False
    assert site_main.templates.env.globals["static_version"] == "10.10"
    src = (REPO_ROOT / "site_tgach" / "main.py").read_text(encoding="utf-8")
    assert "AiohttpSession(proxy=PROXY_URL)" in src
    assert "if SITE_TAGGING_WORKER_ENABLED:" in src


@pytest.mark.asyncio
async def test_fetch_telegram_path_supports_socks5_and_http_proxy():
    class _FakeResp:
        def __init__(self, status, payload):
            self.status = status
            self._payload = payload

        async def json(self):
            return self._payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            self.closed = False
            self.calls = []
            self.kwargs = kwargs

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if "proxy" in kwargs:
                return _FakeResp(200, {"ok": True, "result": {"file_path": "photos/http.jpg"}})
            return _FakeResp(200, {"ok": True, "result": {"file_path": "photos/socks.jpg"}})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    class _FailDirectSession:
        closed = False

        def get(self, url, **kwargs):
            if "proxy" in kwargs:
                return _FakeResp(200, {"ok": True, "result": {"file_path": "photos/http.jpg"}})
            raise RuntimeError("direct blocked")

    fake_socks_session = _FakeSession()
    mock_connector = object()

    with (
        patch.object(site_main, "PROXY_URL", "socks5://127.0.0.1:1080"),
        patch.object(site_main, "GLOBAL_HTTP_SESSION", _FailDirectSession()),
        patch("aiohttp_socks.ProxyConnector.from_url", return_value=mock_connector) as mock_from_url,
        patch("site_tgach.main.aiohttp.ClientSession", return_value=fake_socks_session) as mock_cs,
    ):
        path_res = await site_main._fetch_telegram_path("AgAC_socks", "123:tok")

    assert path_res == "photos/socks.jpg"
    mock_from_url.assert_called_once_with("socks5://127.0.0.1:1080")
    assert mock_cs.call_args.kwargs["connector"] is mock_connector

    # HTTP proxy uses GLOBAL_HTTP_SESSION with proxy=PROXY_URL
    http_session = _FailDirectSession()
    with (
        patch.object(site_main, "PROXY_URL", "http://127.0.0.1:8080"),
        patch.object(site_main, "GLOBAL_HTTP_SESSION", http_session),
    ):
        path_res_http = await site_main._fetch_telegram_path("AgAC_http", "123:tok")
    assert path_res_http == "photos/http.jpg"


@pytest.mark.asyncio
async def test_image_processing_permanent_channel_errors_return_404_or_422_without_sleep():
    from starlette.datastructures import Headers, UploadFile

    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 64

    for exc_factory, expected_status in (
        (lambda: TelegramBadRequest(method=MagicMock(), message="Bad Request: chat not found"), 404),
        (lambda: TelegramBadRequest(method=MagicMock(), message="Forbidden: bot was kicked from the channel chat"), 422),
        (lambda: RuntimeError("Bad Request: have no rights to send a message"), 422),
    ):
        upload = UploadFile(
            file=io.BytesIO(jpeg_bytes),
            filename="test.jpg",
            headers=Headers({"content-type": "image/jpeg"}),
        )
        bot = MagicMock(id=777, token="777:tok")
        bot.send_photo = AsyncMock(side_effect=exc_factory())

        with (
            patch.object(img_proc, "check_file_deduplication", AsyncMock(return_value=None)),
            patch.object(img_proc, "create_thumbnail_in_memory", AsyncMock(return_value=None)),
            patch.object(img_proc, "check_phash_ban", AsyncMock(return_value=False)),
            patch.object(img_proc.asyncio, "sleep", AsyncMock()) as mock_sleep,
        ):
            with pytest.raises(HTTPException) as exc_info:
                await img_proc.process_and_upload_image(upload, 10 * 1024 * 1024, bot, -100123456)

        assert exc_info.value.status_code == expected_status
        assert "Storage channel unavailable" in exc_info.value.detail
        # anyio UploadFile.read uses sleep(0) checkpoints; no retry sleep (>0) may occur
        assert all((c.args[0] if c.args else 0) == 0 for c in mock_sleep.await_args_list)
        assert bot.send_photo.await_count == 1


@pytest.mark.asyncio
async def test_upload_with_bot_pool_no_4_bot_storm_and_uses_archive_channel_fallback():
    import itertools

    b1 = MagicMock(id=1, token="1:t")
    b2 = MagicMock(id=2, token="2:t")
    b3 = MagicMock(id=3, token="3:t")
    b4 = MagicMock(id=4, token="4:t")

    pool = MagicMock()
    pool.iterators = {"ru": itertools.cycle([(1, b1), (2, b2), (3, b3), (4, b4)])}
    pool.bots_map = {"ru": {1: b1, 2: b2, 3: b3, 4: b4}}
    pool.init_stream = MagicMock()
    pool.get_next_bot = MagicMock(side_effect=itertools.cycle([(1, b1), (2, b2), (3, b3), (4, b4)]))

    fobj = MagicMock(content_type="image/jpeg")
    fobj.seek = AsyncMock()

    # Case A: Dead channel with NO DB fallbacks stops after 1 attempt (not 4 bots)
    calls_no_fb = []

    async def _fail_dead(_f, _m, bot_inst, cid):
        calls_no_fb.append((bot_inst.id, cid))
        raise HTTPException(status_code=404, detail="Storage channel unavailable: chat not found")

    with (
        patch.object(site_main, "global_bot_pool", pool),
        patch.object(site_main, "process_and_upload_image", side_effect=_fail_dead),
        patch("common.database.get_active_archive_channels", AsyncMock(return_value=[])),
    ):
        res = await site_main.upload_with_bot_pool(fobj, "ru", -100111, 1024 * 1024, MagicMock())

    assert res == (None, None)
    assert len(calls_no_fb) == 1

    # Case B: Dead channel falls back to standby_private ArchiveChannels (ignores public_open)
    calls_fb = []

    async def _ok_on_fallback(_f, _m, bot_inst, cid):
        calls_fb.append((bot_inst.id, cid))
        if cid == -100111:
            raise HTTPException(status_code=422, detail="Storage channel unavailable: bot was kicked")
        if cid == -100333:
            return {"original_file_id": "AgAC_ok", "type": "image"}
        raise AssertionError(f"Unexpected channel {cid}")

    db_rows = [
        {"channel_id": -100999, "role": "public_open", "priority": 10},
        {"channel_id": -100333, "role": "standby_private", "priority": 30},
    ]
    with (
        patch.object(site_main, "global_bot_pool", pool),
        patch.object(site_main, "process_and_upload_image", side_effect=_ok_on_fallback),
        patch("common.database.get_active_archive_channels", AsyncMock(return_value=db_rows)),
    ):
        res_ok, _ = await site_main.upload_with_bot_pool(fobj, "ru", -100111, 1024 * 1024, MagicMock())

    assert res_ok == {"original_file_id": "AgAC_ok", "type": "image"}
    assert [c for _, c in calls_fb] == [-100111, -100333]


def test_api_create_post_returns_503_when_all_uploads_fail(isolated_test_db):
    client = TestClient(site_main.app, raise_server_exceptions=False)
    site_main.app.state.file_uploader_bot = MagicMock()

    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="US")),
        patch("site_tgach.main.get_system_setting", AsyncMock(return_value="false")),
        patch("site_tgach.main.verify_pow", return_value=True),
        patch("site_tgach.main.get_user_status", AsyncMock(return_value=None)),
        patch("site_tgach.main.get_shadow_mute_status", AsyncMock(return_value=False)),
        patch("site_tgach.main.upload_with_bot_pool", AsyncMock(return_value=(None, None))),
        patch("site_tgach.main.create_post", AsyncMock(return_value=99999)) as mock_create,
    ):
        res = client.post(
            "/api/post/b",
            data={"post_mode": "new_thread", "text": "hello with image"},
            files={"images": ("cat.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 32, "image/jpeg")},
        )

    assert res.status_code == 503
    mock_create.assert_not_awaited()


def test_api_create_post_keeps_shadow_filter_for_banned_file(isolated_test_db):
    client = TestClient(site_main.app, raise_server_exceptions=False)
    site_main.app.state.file_uploader_bot = MagicMock()

    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="US")),
        patch("site_tgach.main.get_system_setting", AsyncMock(return_value="false")),
        patch("site_tgach.main.verify_pow", return_value=True),
        patch("site_tgach.main.get_user_status", AsyncMock(return_value=None)),
        patch("site_tgach.main.get_shadow_mute_status", AsyncMock(return_value=False)),
        patch(
            "site_tgach.main.upload_with_bot_pool",
            AsyncMock(return_value=({"banned": True, "filename": "bad.jpg", "reason": "SHA256"}, 1)),
        ),
    ):
        res = client.post(
            "/api/post/b",
            data={"post_mode": "new_thread", "text": ""},
            files={"images": ("bad.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 32, "image/jpeg")},
        )

    assert res.status_code == 200
    assert res.json().get("Status") == "OK"


@pytest.mark.asyncio
async def test_proxy_protected_telegram_file_does_not_spam_mirror_queue(isolated_test_db):
    def _make_mock_session():
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {"Content-Type": "image/jpeg"}
        mock_resp.release = MagicMock()

        async def _iter(_sz):
            yield b"ok"

        mock_resp.content = MagicMock()
        mock_resp.content.iter_chunked = _iter
        sess = AsyncMock()
        sess.get.return_value = mock_resp
        return sess

    site_main._MIRROR_ENQUEUE_COOLDOWN.clear()
    add_q = AsyncMock()
    sess = _make_mock_session()

    # 1. Catbox globally disabled -> must NOT enqueue
    with (
        patch.object(site_main, "_get_shared_aiohttp_session", return_value=sess),
        patch.object(site_main, "is_catbox_available", return_value=False),
        patch.object(site_main, "get_file_mirrors", AsyncMock(return_value={})),
        patch.object(site_main, "add_to_mirror_queue", add_q),
    ):
        await site_main._proxy_protected_telegram_file("fid_disabled", "photos/a.jpg", "tok")
    add_q.assert_not_awaited()

    # 2. Existing external (non-tg_*) mirror -> must NOT enqueue
    site_main._MIRROR_ENQUEUE_COOLDOWN.clear()
    with (
        patch.object(site_main, "_get_shared_aiohttp_session", return_value=sess),
        patch.object(site_main, "is_catbox_available", return_value=True),
        patch.object(site_main, "get_file_mirrors", AsyncMock(return_value={"pixhost": "https://img1.pixhost.to/x.jpg"})),
        patch.object(site_main, "add_to_mirror_queue", add_q),
    ):
        await site_main._proxy_protected_telegram_file("fid_has_ext", "photos/b.jpg", "tok")
    add_q.assert_not_awaited()

    # 3. Only tg_shadow exists -> enqueues once; repeat view skips
    site_main._MIRROR_ENQUEUE_COOLDOWN.clear()
    with (
        patch.object(site_main, "_get_shared_aiohttp_session", return_value=sess),
        patch.object(site_main, "is_catbox_available", return_value=True),
        patch.object(site_main, "get_file_mirrors", AsyncMock(return_value={"tg_shadow": "AgAC_s"})),
        patch.object(site_main, "add_to_mirror_queue", add_q),
    ):
        await site_main._proxy_protected_telegram_file("fid_tg_only", "photos/c.jpg", "tok")
        await site_main._proxy_protected_telegram_file("fid_tg_only", "photos/c.jpg", "tok")
    add_q.assert_awaited_once_with("fid_tg_only", "catbox")
    site_main._MIRROR_ENQUEUE_COOLDOWN.clear()


# ==============================================================================
# 4. MIRROR WORKER: attempts >= MAX_MIRROR_ATTEMPTS & no bump while paused
# ==============================================================================
@pytest.mark.asyncio
async def test_mirror_worker_retires_at_exact_max_attempts_and_cleanup_deletes_equal(tmp_path):
    remove_task = AsyncMock()
    task = {
        "id": 500,
        "file_id": "AgAC_exact_max",
        "mirror_type": "catbox",
        "attempts": mirror_mod.MAX_MIRROR_ATTEMPTS,
    }
    with (
        patch.object(mirror_mod, "is_catbox_available", return_value=True),
        patch.object(mirror_mod, "is_0x0_available", return_value=True),
        patch.object(mirror_mod, "remove_mirror_task", remove_task),
    ):
        await mirror_mod._process_single_task(task)
    remove_task.assert_awaited_once_with(500)

    db_file = tmp_path / "mirror_eq.db"
    async with aiosqlite.connect(db_file) as adb:
        await adb.executescript(
            """
            CREATE TABLE MirrorQueue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id TEXT NOT NULL,
                mirror_type TEXT NOT NULL,
                attempts INTEGER DEFAULT 0,
                next_run_at REAL
            );
            CREATE TABLE FileMirrors (
                file_id TEXT NOT NULL,
                mirror_type TEXT NOT NULL,
                url TEXT NOT NULL
            );
            CREATE TABLE PostFiles (
                original_file_id TEXT,
                thumbnail_file_id TEXT
            );
            """
        )
        now = time.time()
        await adb.execute(
            "INSERT INTO MirrorQueue (file_id, mirror_type, attempts, next_run_at) VALUES ('fid_eq', 'catbox', ?, ?)",
            (mirror_mod.MAX_MIRROR_ATTEMPTS, now),
        )
        await adb.execute(
            "INSERT INTO MirrorQueue (file_id, mirror_type, attempts, next_run_at) VALUES ('fid_keep', 'catbox', ?, ?)",
            (mirror_mod.MAX_MIRROR_ATTEMPTS - 1, now),
        )
        await adb.execute("INSERT INTO PostFiles VALUES ('fid_keep', NULL)")
        await adb.commit()

        from common.db_pool import LazyLock

        with (
            patch("common.db_pool.get_pool", return_value=adb),
            patch("common.db_pool.db_lock", LazyLock()),
        ):
            stats = await mirror_mod.cleanup_mirror_queue(batch_size=10, max_batches=5)
        assert stats["max_attempts"] == 1
        async with adb.execute("SELECT file_id FROM MirrorQueue") as cur:
            assert [r[0] for r in await cur.fetchall()] == ["fid_keep"]


@pytest.mark.asyncio
async def test_mirror_worker_paused_does_not_bump_attempts_past_cap(tmp_path):
    db_file = tmp_path / "mirror_paused.db"
    import asyncio

    async with aiosqlite.connect(db_file) as adb:
        await adb.execute(
            """
            CREATE TABLE MirrorQueue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id TEXT NOT NULL,
                mirror_type TEXT NOT NULL,
                attempts INTEGER DEFAULT 0,
                next_run_at REAL
            )
            """
        )
        old_ts = time.time() - 60
        capped = mirror_mod.MAX_MIRROR_ATTEMPTS - 1
        await adb.execute(
            "INSERT INTO MirrorQueue (id, file_id, mirror_type, attempts, next_run_at) VALUES (77, 'BAAC_vid', 'catbox', ?, ?)",
            (capped, old_ts),
        )
        await adb.commit()

        from common.db_pool import LazyLock

        reschedule = AsyncMock()
        with (
            patch.object(mirror_mod, "is_catbox_available", return_value=False),
            patch.object(mirror_mod, "is_0x0_available", return_value=False),
            patch.object(mirror_mod, "get_file_mirrors", AsyncMock(return_value={})),
            patch.object(mirror_mod, "reschedule_mirror_task", reschedule),
            patch("common.db_pool.get_pool", return_value=adb),
            patch("common.db_pool.db_lock", LazyLock()),
        ):
            await mirror_mod._process_single_task(
                {"id": 77, "file_id": "BAAC_vid", "mirror_type": "catbox", "attempts": capped}
            )

        reschedule.assert_not_awaited()
        async with adb.execute("SELECT attempts, next_run_at FROM MirrorQueue WHERE id = 77") as cur:
            attempts, next_run_at = await cur.fetchone()
        assert attempts == capped
        assert next_run_at > time.time() + 3000


# ==============================================================================
# 5. CATBOX PERSISTENCE & CORRUPT FILE SAFETY
# ==============================================================================
@pytest.mark.asyncio
async def test_catbox_persists_global_pause_and_handles_corrupt_json(tmp_path, monkeypatch):
    state_file = tmp_path / "catbox_state.json"
    orig_disabled = catbox._CATBOX_GLOBAL_DISABLED_UNTIL
    orig_hash = catbox.CATBOX_HASH
    try:
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setattr(catbox, "_CATBOX_STATE_PATH", state_file)
        catbox._CATBOX_GLOBAL_DISABLED_UNTIL = 0.0
        catbox.CATBOX_HASH = None

        resp = httpx.Response(412, text="Uploads paused due to storage issues")
        with patch.object(catbox, "_send_request", AsyncMock(return_value=resp)):
            assert await catbox.upload_bytes_to_catbox(b"data", "a.jpg") is None

        assert state_file.exists()
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["global_disabled_until"] > time.time() + 7000

        # Reload recovers deadline
        assert catbox._load_catbox_state() == saved["global_disabled_until"]

        # Corrupt JSON returns 0.0 cleanly
        state_file.write_text("{not valid json", encoding="utf-8")
        assert catbox._load_catbox_state() == 0.0
    finally:
        catbox._CATBOX_GLOBAL_DISABLED_UNTIL = orig_disabled
        catbox.CATBOX_HASH = orig_hash


def test_catbox_skips_disk_write_under_pytest(tmp_path, monkeypatch):
    state_file = tmp_path / "should_not_exist.json"
    monkeypatch.setattr(catbox, "_CATBOX_STATE_PATH", state_file)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "active")
    catbox._save_catbox_state(time.time() + 7200)
    assert not state_file.exists()


# ==============================================================================
# 6. .action-report TEMPLATES, CSS PARITY & DOMAIN ISOLATION
# ==============================================================================
def test_action_report_buttons_present_in_post_templates():
    expected_counts = {
        "board.jinja2": 2,
        "thread.jinja2": 2,
        "overboard.jinja2": 2,
        "chat.jinja2": 1,
        "search_results.jinja2": 1,
    }
    pattern = re.compile(
        r'<a[^>]*class="[^"]*\baction-report\b[^"]*"[^>]*data-post-num="\{\{[^}]+\}\}"[^>]*>([^<]+)</a>'
    )
    for tpl_name, min_count in expected_counts.items():
        text = (REPO_ROOT / "site_tgach" / "templates" / tpl_name).read_text(encoding="utf-8")
        assert 'id="report-modal"' in text, f"{tpl_name} missing #report-modal"
        matches = pattern.findall(text)
        assert len(matches) >= min_count, f"{tpl_name}: expected >={min_count} .action-report links, got {len(matches)}"


def test_css_action_report_mobile_target_and_bundle_parity():
    src_path = REPO_ROOT / "site_tgach/static/css/style.src.css"
    raw = src_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    css = raw.decode("utf-8")
    assert ".post-actions .action-report" in css
    assert "min-height: 44px;" in css
    src_sha = hashlib.sha256(raw).hexdigest()
    assert hashlib.sha256((REPO_ROOT / "site_tgach/static/css/style.css").read_bytes()).hexdigest() == src_sha
    assert hashlib.sha256(gzip.decompress((REPO_ROOT / "site_tgach/static/css/style.css.gz").read_bytes())).hexdigest() == src_sha
    min_raw = (REPO_ROOT / "site_tgach/static/css/style.min.css").read_bytes()
    assert len(min_raw) < len(raw)
    assert hashlib.sha256(gzip.decompress((REPO_ROOT / "site_tgach/static/css/style.min.css.gz").read_bytes())).hexdigest() == hashlib.sha256(min_raw).hexdigest()
