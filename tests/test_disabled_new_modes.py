import unittest
from unittest.mock import AsyncMock
import asyncio

from main import (
    cmd_matrix,
    cmd_america,
    cmd_holiday,
    cmd_oldweb,
    cmd_jewish,
    _trigger_generic_mode,
    UNFINISHED_NEW_MODES
)

class TestDisabledNewModes(unittest.TestCase):
    def setUp(self):
        self.mock_message = AsyncMock()
        self.mock_message.answer = AsyncMock()

    def test_unfinished_modes_set(self):
        expected_modes = {'matrix_mode', 'america_mode', 'oldweb_mode', 'jewish_mode'}
        self.assertEqual(UNFINISHED_NEW_MODES, expected_modes)
        self.assertNotIn('holiday_mode', UNFINISHED_NEW_MODES)

    def test_cmd_matrix(self):
        asyncio.run(cmd_matrix(self.mock_message, 'b', 'ru'))
        self.mock_message.answer.assert_called_once_with("⚠️ Данный режим не активен и находится в разработке.")

    def test_cmd_america(self):
        asyncio.run(cmd_america(self.mock_message, 'b', 'ru'))
        self.mock_message.answer.assert_called_once_with("⚠️ Данный режим не активен и находится в разработке.")

    def test_cmd_holiday(self):
        from unittest.mock import patch
        self.mock_message.delete = AsyncMock()
        with patch("main.check_cooldown", AsyncMock(return_value=True)), \
             patch("main.create_post", AsyncMock(return_value=777)), \
             patch("main.format_header", AsyncMock(return_value="hdr")), \
             patch("main.update_post_content", AsyncMock()), \
             patch("main.enqueue_board_message", AsyncMock()), \
             patch("main._activate_mode", AsyncMock()), \
             patch("main.spawn_task"), \
             patch("main.disable_mode_after_delay", return_value=None):
            asyncio.run(cmd_holiday(self.mock_message, 'b', 'ru'))
        self.mock_message.answer.assert_not_called()

    def test_cmd_oldweb(self):
        asyncio.run(cmd_oldweb(self.mock_message, 'b', 'ru'))
        self.mock_message.answer.assert_called_once_with("⚠️ Данный режим не активен и находится в разработке.")

    def test_cmd_jewish(self):
        asyncio.run(cmd_jewish(self.mock_message, 'b', 'ru'))
        self.mock_message.answer.assert_called_once_with("⚠️ Данный режим не активен и находится в разработке.")

    def test_trigger_generic_mode_interception(self):
        for mode in UNFINISHED_NEW_MODES:
            mock_msg = AsyncMock()
            asyncio.run(_trigger_generic_mode(mock_msg, 'b', 'ru', mode, [], 300, 'TEST'))
            mock_msg.answer.assert_called_once_with("⚠️ Данный режим не активен и находится в разработке.")

if __name__ == '__main__':
    unittest.main()
