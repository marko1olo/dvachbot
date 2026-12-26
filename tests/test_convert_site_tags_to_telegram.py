import os
import sys
import unittest
from pathlib import Path
import asyncio

# Setup env variables before importing main to prevent side effects
os.environ["SECRET_KEY"] = "test"
os.environ["BOT_TOKEN"] = "test"
os.environ["OPENAI_API_KEY"] = "test"
os.environ['ADMIN_CHAT_ID'] = '123456789'
os.environ['API_ID'] = '123'
os.environ['API_HASH'] = 'test_hash'
os.environ['BASE_URL'] = 'http://test.com'

# Setup asyncio loop for Pyrogram imports
try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Now import the module
from main import convert_site_tags_to_telegram

class TestConvertSiteTagsToTelegram(unittest.TestCase):
    def test_empty_string(self):
        self.assertEqual(convert_site_tags_to_telegram(""), "")
        self.assertEqual(convert_site_tags_to_telegram(None), "")

    def test_plain_text(self):
        text = "Hello world! This is a simple test without any tags."
        self.assertEqual(convert_site_tags_to_telegram(text), text)

    def test_basic_tags(self):
        self.assertEqual(convert_site_tags_to_telegram("[b]bold[/b]"), "<b>bold</b>")
        self.assertEqual(convert_site_tags_to_telegram("[i]italic[/i]"), "<i>italic</i>")
        self.assertEqual(convert_site_tags_to_telegram("[u]underline[/u]"), "<u>underline</u>")
        self.assertEqual(convert_site_tags_to_telegram("[s]strikethrough[/s]"), "<s>strikethrough</s>")
        self.assertEqual(convert_site_tags_to_telegram("||hidden||"), "<tg-spoiler>hidden</tg-spoiler>")
        self.assertEqual(convert_site_tags_to_telegram("[blur]hidden[/blur]"), "<tg-spoiler>hidden</tg-spoiler>")
        self.assertEqual(convert_site_tags_to_telegram("[shake]hidden[/shake]"), "<i>hidden</i>")
        self.assertEqual(convert_site_tags_to_telegram("[rainbow]hidden[/rainbow]"), "<code>hidden</code>")
        self.assertEqual(convert_site_tags_to_telegram("[glitch]hidden[/glitch]"), "<s><code>hidden</code></s>")
        self.assertEqual(convert_site_tags_to_telegram("[code]print('hello')[/code]"), "<code>print('hello')</code>")

    def test_multiple_tags(self):
        text = "This is [b]bold[/b] and this is [i]italic[/i] text."
        expected = "This is <b>bold</b> and this is <i>italic</i> text."
        self.assertEqual(convert_site_tags_to_telegram(text), expected)

    def test_nested_tags(self):
        text = "[b]Bold and [i]italic[/i][/b]"
        expected = "<b>Bold and <i>italic</i></b>"
        self.assertEqual(convert_site_tags_to_telegram(text), expected)

    def test_re_dotall(self):
        # Ensure newlines inside tags are handled correctly
        text = "[code]line 1\nline 2[/code]"
        expected = "<code>line 1\nline 2</code>"
        self.assertEqual(convert_site_tags_to_telegram(text), expected)

    def test_mismatched_tags(self):
        # Tags that are opened but not closed
        text = "[b]this is bold without closing tag"
        self.assertEqual(convert_site_tags_to_telegram(text), text)

        # Tags that are closed but not opened
        text = "this is bold without opening tag[/b]"
        self.assertEqual(convert_site_tags_to_telegram(text), text)

    def test_nested_same_tags(self):
        text = "[b]outer [b]inner[/b][/b]"
        # First `[b]` matches up to first `[/b]`: <b>outer [b]inner</b>[/b]
        expected = "<b>outer [b]inner</b>[/b]"
        self.assertEqual(convert_site_tags_to_telegram(text), expected)


class TestCommonParsersAndSanitizersEdgeCases(unittest.TestCase):
    def test_balance_html_tags_edge_cases(self):
        from common.html_utils import balance_html_tags

        self.assertEqual(balance_html_tags("<b><i>text</b>"), "<b><i>text</i></b>")
        self.assertEqual(balance_html_tags("</b></i>hello<b>"), "hello<b></b>")
        self.assertEqual(balance_html_tags("<b/>hello"), "<b/>hello")
        self.assertEqual(
            balance_html_tags("<tg-spoiler>secret"),
            "<tg-spoiler>secret</tg-spoiler>",
        )

    def test_sanitize_html_edge_cases(self):
        from common.text_utils import sanitize_html

        # Space after < in <a or </a and slash-separated attributes must be neutralized
        self.assertNotIn("onclick", sanitize_html('<b/onclick=alert(1)>hi</b>').lower())
        self.assertNotIn("style=", sanitize_html('<b/style=position:fixed>hi</b>').lower())
        res_spaced_a = sanitize_html('< a onclick="alert(1)" href="https://example.com">link</ a>')
        self.assertNotIn("onclick", res_spaced_a.lower())
        self.assertEqual(res_spaced_a, '<a href="https://example.com">link</a>')
        # Hex numeric entities preserved
        self.assertEqual(sanitize_html("emoji &#x1F600; ok"), "emoji &#x1F600; ok")

    def test_clean_html_for_tg_edge_cases(self):
        from common.text_utils import clean_html_for_tg

        self.assertEqual(
            clean_html_for_tg("<tg-spoiler>hidden</tg-spoiler>"),
            "<tg-spoiler>hidden</tg-spoiler>",
        )
        self.assertEqual(clean_html_for_tg("`*args, **kwargs`"), "<code>*args, **kwargs</code>")
        cleaned_xss = clean_html_for_tg('<b onclick="alert(1)">bold</b> <a href="javascript:alert(1)">click</a>')
        self.assertNotIn("onclick", cleaned_xss.lower())
        self.assertNotIn("javascript:", cleaned_xss.lower())
        self.assertEqual(cleaned_xss, "<b>bold</b> click")

    def test_text_chunker_utf16_and_tag_boundaries(self):
        from common.text_chunker import (
            chunk_html_message,
            count_tg_utf16_units,
            safe_html_truncate,
        )
        from common.html_utils import balance_html_tags

        # Astral emoji UTF-16 counting & chunking
        emoji_html = "<b>" + ("🔥" * 40) + "</b>"
        chunks = chunk_html_message(emoji_html, max_chars=30)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(count_tg_utf16_units(ch), 30)
            self.assertEqual(ch, balance_html_tags(ch))
            self.assertNotEqual(ch, "<b></b>")

        # Long <a> tag + entities must never be sliced mid-tag/entity
        long_link = '<a href="https://example.com/' + ("a" * 35) + '">click</a> &amp; ' + ("word " * 20)
        link_chunks = chunk_html_message(long_link, max_chars=45)
        for ch in link_chunks:
            self.assertEqual(ch, balance_html_tags(ch))
            self.assertNotIn("<a href=\"https://example.com/aaaa\n", ch)

        # safe_html_truncate on small max_units and leading tag
        self.assertEqual(safe_html_truncate("<b>hello world</b>", max_units=8), "<b>…</b>")
        self.assertEqual(safe_html_truncate("<b>hello world</b>", max_units=9), "<b>h…</b>")
        self.assertNotIn("<…", safe_html_truncate('<a href="https://very-long-url.example.com">x</a>', max_units=10))

    def test_latex_forward_json_http_edge_cases(self):
        import json
        import httpx
        from common.latex_utils import normalize_latex
        from common.forward_utils import format_forwarded_quote
        from common.json_utils import fast_json_dumps, fast_json_loads
        from common.http_utils import is_retryable_error

        self.assertEqual(normalize_latex(r"\sqrt[3]{8} + \frac{\frac{1}{2}}{3}"), "³√(8) + ((1)/(2))/(3)")
        self.assertEqual(normalize_latex(r"C:\to\in\file.txt"), r"C:\to\in\file.txt")

        # Two separate blockquotes must not trick outer blockquote detector
        two_quotes = "<blockquote>A</blockquote>\n\n🟣 Пост №123\nтекст\n<blockquote>B</blockquote>"
        wrapped = format_forwarded_quote(two_quotes, is_forward=True, expandable=False)
        self.assertTrue(wrapped.startswith("<blockquote>"))
        self.assertIn("<i>«A»</i>", wrapped)

        # JSON utils: int dict keys + empty vs broken JSON
        dumped = fast_json_dumps({1: "тест"})
        self.assertEqual(fast_json_loads(dumped), {"1": "тест"})
        self.assertIsNone(fast_json_loads(""))
        with self.assertRaises(json.JSONDecodeError):
            fast_json_loads("{broken")

        # HTTP utils: HTTPStatusError with response=None must not raise AttributeError
        req = httpx.Request("GET", "https://example.com")
        err = httpx.HTTPStatusError("no resp", request=req, response=None)  # type: ignore[arg-type]
        self.assertFalse(is_retryable_error(err))


if __name__ == '__main__':
    unittest.main()
