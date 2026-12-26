import unittest
from unittest.mock import patch
import os
import sys

# we need to set env vars before importing main
os.environ["SECRET_KEY"] = "test-secret-key-12345"
os.environ["BOT_TOKEN"] = "123:test"

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from site_tgach import main

class TestLocalizeBoards(unittest.TestCase):
    def setUp(self):
        # Reset the lru_cache for predictable testing
        main.localize_boards.cache_clear()

    def tearDown(self):
        main.localize_boards.cache_clear()

    @patch.object(main, 'BOARD_CONFIG', {
        'b': {'description': {'ru': 'Бред', 'en': 'Random', 'jp': 'ランダム'}},
        'a': {'description': {'ru': 'Аниме'}},
        'c': {'description': {'en': 'Anime', 'jp': 'アニメ'}},
        'd': {'description': {'jp': 'アニメ'}},
    })
    def test_localize_boards_with_dict_description(self):
        # Test language 'ru'
        ru_boards = main.localize_boards('ru')
        self.assertEqual(ru_boards['b']['description'], 'Бред')
        self.assertEqual(ru_boards['a']['description'], 'Аниме')
        self.assertEqual(ru_boards['c']['description'], 'Anime') # Fallback to en
        self.assertEqual(ru_boards['d']['description'], 'アニメ') # Fallback to first available (jp)

        # Clear cache since it relies on BOARD_CONFIG which we are testing with patched value
        main.localize_boards.cache_clear()

        # Test language 'en'
        en_boards = main.localize_boards('en')
        self.assertEqual(en_boards['b']['description'], 'Random')
        self.assertEqual(en_boards['a']['description'], 'Аниме') # Fallback to ru, then first available
        self.assertEqual(en_boards['c']['description'], 'Anime')

    @patch.object(main, 'BOARD_CONFIG', {
        'str_board': {'description': 'String Description'},
        'num_board': {'description': 123},
        'none_board': {'description': None}
    })
    def test_localize_boards_with_non_dict_description(self):
        boards = main.localize_boards('ru')

        # localize_boards copies each board dict and stringifies non-dict descriptions
        self.assertEqual(boards['str_board'], {'description': 'String Description'})
        self.assertIsNot(boards['str_board'], main.BOARD_CONFIG['str_board'])

        # For non-str/non-dict, it copies and converts to string:
        self.assertEqual(boards['num_board']['description'], '123')
        self.assertIsNot(boards['num_board'], main.BOARD_CONFIG['num_board'])

        self.assertEqual(boards['none_board']['description'], 'None')
        self.assertIsNot(boards['none_board'], main.BOARD_CONFIG['none_board'])

if __name__ == '__main__':
    unittest.main()
