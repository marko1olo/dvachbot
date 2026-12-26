import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError

import site_tgach.backup as backup_mod
import site_tgach.main as site_main
import site_tgach.mirror_worker as mirror_mod
import site_tgach.mtproto_client as mtproto_mod


class TestSiteHealthMirrorBackupFixes:
    @pytest.mark.asyncio
    async def test_health_endpoint_registered_and_returns_ok(self, isolated_test_db):
        assert "/health" in site_main.SITE_HEALTH_PATHS
        route_paths = {getattr(r, "path", None) for r in site_main.app.routes}
        assert "/health" in route_paths
        assert "/healthz" in route_paths

        resp = await site_main.site_healthz()
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_backup_skips_deactivated_admin_across_parts_and_runs(self, isolated_test_db, tmp_path):
        part1 = tmp_path / "backup_test.zip.001"
        part2 = tmp_path / "backup_test.zip.002"
        part1.write_bytes(b"part1")
        part2.write_bytes(b"part2")

        sent_to = []

        async def fake_send_document(chat_id, document, caption, parse_mode, request_timeout):
            sent_to.append((chat_id, document.filename))
            if chat_id == 7716348189:
                raise TelegramForbiddenError(
                    method=MagicMock(),
                    message="Forbidden: user is deactivated",
                )

        bot = MagicMock()
        bot.send_document = AsyncMock(side_effect=fake_send_document)

        orig_connect = backup_mod.aiosqlite.connect
        backup_out = str(tmp_path / "backup_out.db")

        backup_mod._DISABLED_BACKUP_ADMINS.clear()
        with (
            patch.object(backup_mod, "ADMIN_IDS", [7716348189, 100001]),
            patch.object(
                backup_mod.aiosqlite,
                "connect",
                side_effect=lambda *_a, **_k: orig_connect(backup_out),
            ),
            patch.object(
                backup_mod,
                "_pack_and_split_sync",
                side_effect=lambda *_args: ([str(part1), str(part2)], []),
            ),
            patch.object(backup_mod.asyncio, "sleep", new=AsyncMock()),
        ):
            ok1 = await backup_mod.create_db_backup(bot)
            assert ok1 is True
            assert 7716348189 in backup_mod._DISABLED_BACKUP_ADMINS
            # Deactivated admin tried once (part 1 only), active admin got both parts.
            assert sent_to == [
                (7716348189, "backup_test.zip.001"),
                (100001, "backup_test.zip.001"),
                (100001, "backup_test.zip.002"),
            ]

            sent_to.clear()
            part1.write_bytes(b"part1")
            part2.write_bytes(b"part2")
            ok2 = await backup_mod.create_db_backup(bot)
            assert ok2 is True
            # Second run skips disabled admin completely without calling Telegram API.
            assert sent_to == [
                (100001, "backup_test.zip.001"),
                (100001, "backup_test.zip.002"),
            ]
        backup_mod._DISABLED_BACKUP_ADMINS.clear()

    @pytest.mark.asyncio
    async def test_mirror_worker_defers_non_photo_when_catbox_and_0x0_unavailable(self, isolated_test_db):
        reschedule = AsyncMock()
        get_owner = AsyncMock()
        task = {
            "id": 999,
            "file_id": "BAACAgIAAxTestVideoId",
            "mirror_type": "catbox",
            "attempts": 0,
        }
        with (
            patch.object(mirror_mod, "is_0x0_available", return_value=False),
            patch.object(mirror_mod, "is_catbox_available", return_value=False),
            patch.object(mirror_mod, "get_file_mirrors", new=AsyncMock(return_value={})),
            patch.object(mirror_mod, "reschedule_mirror_task", new=reschedule),
            patch.object(mirror_mod, "get_file_owner_id", new=get_owner),
        ):
            await mirror_mod._process_single_task(task)

        reschedule.assert_awaited_once_with(999, 0)
        get_owner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mirror_worker_dead_non_photo_removes_without_error_log(self, isolated_test_db, caplog):
        remove_task = AsyncMock()
        bot = MagicMock()
        bot.token = "123456:TESTTOKEN"
        bot.get_file = AsyncMock(side_effect=Exception("Telegram server says - Bad Request: wrong file_id"))

        task = {
            "id": 1001,
            "file_id": "BQACAgIAAxDeadDocId",
            "mirror_type": "catbox",
            "attempts": 0,
        }
        caplog.set_level(logging.INFO, logger=mirror_mod.logger.name)
        with (
            patch.object(mirror_mod, "is_catbox_available", return_value=True),
            patch.object(mirror_mod, "get_file_mirrors", new=AsyncMock(return_value={})),
            patch.object(mirror_mod, "get_file_owner_id", new=AsyncMock(return_value=123456)),
            patch.object(mirror_mod, "_resolve_file_bot", return_value=(bot, True)),
            patch.object(mirror_mod, "_find_msg_info", new=AsyncMock(return_value=None)),
            patch.object(mirror_mod, "remove_mirror_task", new=remove_task),
        ):
            await mirror_mod._process_single_task(task)

        remove_task.assert_awaited_once_with(1001)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.asyncio
    async def test_mtproto_floodwait_returns_false_and_sets_cooldown(self, isolated_test_db):
        fake_client = MagicMock()

        class FakeFloodWait(Exception):
            def __init__(self, value):
                self.value = value
                super().__init__(f"A wait of {value} seconds is required")

        fake_client.download_media = AsyncMock(side_effect=FakeFloodWait(120))
        prev_global = mtproto_mod._GLOBAL_MTPROTO_FLOOD_UNTIL
        mtproto_mod._GLOBAL_MTPROTO_FLOOD_UNTIL = 0.0
        try:
            with (
                patch.object(mtproto_mod, "API_ID", "12345"),
                patch.object(mtproto_mod, "API_HASH", "hash"),
                patch.object(mtproto_mod, "FloodWait", FakeFloodWait),
                patch.object(mtproto_mod, "get_active_client", new=AsyncMock(return_value=fake_client)),
                patch.object(mtproto_mod, "_save_flood_state"),
            ):
                ok = await mtproto_mod.download_file_mtproto(
                    "999999:TESTTOKEN",
                    "BAACAgIAAxTest",
                    "scratch_unused.bin",
                )
            assert ok is False
            assert mtproto_mod._GLOBAL_MTPROTO_FLOOD_UNTIL > 0.0
        finally:
            mtproto_mod._GLOBAL_MTPROTO_FLOOD_UNTIL = prev_global
