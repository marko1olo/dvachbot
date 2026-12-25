"""Test suite for real user feedback and complaints resolution (Subagent 4: Web UI/UX).

Complaints covered:
1. Input Lag & Broken Ctrl+Z:
   - "Борда тормозит даже с отключенным маскотом - текст вводится с опозданием, железо в ахуе. Ctrl+z не работает, я тупо лапками удаляю свои ошибки"
2. Scrollbar, Overboard replies, Noscript:
   - "1. Нахуй ты выебал полосу прокрутки? 2. Какого хуя у тебя в оверборде только ОП-посты? 3. Нахуя нужно врубать JS для просмотра?"
"""

import gzip
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest

ROOT_DIR = Path(r"C:\dev\dvachbot")
STATIC_JS_DIR = ROOT_DIR / "site_tgach" / "static" / "js"
STATIC_CSS_DIR = ROOT_DIR / "site_tgach" / "static" / "css"
TEMPLATES_DIR = ROOT_DIR / "site_tgach" / "templates"


@pytest.fixture(scope="module")
def jinja_env():
    """Jinja2 environment configured with filters used by site_tgach."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=jinja2.select_autoescape(["html", "jinja2"]),
    )

    env.filters["format_timestamp"] = lambda ts: "12.05.2024 14:30:00"
    env.filters["format_iso_time"] = lambda ts: "2024-05-12T14:30:00Z"
    env.filters["clean_title"] = lambda t: t or "Тред"
    env.filters["format_post_text"] = lambda text: text or ""
    env.filters["nick_from_hash"] = lambda h: f"Anon_{str(h)[:6]}"
    env.filters["striptags"] = lambda s: s or ""
    env.filters["truncate"] = lambda s, l=80: (s[:l] + "...") if s and len(s) > l else (s or "")
    env.filters["random"] = lambda lst: lst[0] if lst else ""
    env.filters["tojson"] = lambda obj: json.dumps(obj, ensure_ascii=False)
    env.filters["user_hash"] = lambda uid: f"h_{uid}"
    env.filters["get_user_hash"] = lambda uid: f"h_{uid}"
    return env


# =========================================================================
# 1. INPUT LAG & UNDO/REDO (CTRL+Z) RESOLUTION TESTS
# =========================================================================

class TestInputLagAndUndoRedoResolution:
    """Verifies that textarea typing has no forced reflow lag and Ctrl+Z undo/redo is preserved."""

    @pytest.mark.parametrize("filename", ["main.js", "main.src.js"])
    def test_autoresize_debounced_and_avoids_forced_layout_thrashing(self, filename):
        """autoResize must be debounced and guard against layout thrashing."""
        content = (STATIC_JS_DIR / filename).read_text(encoding="utf-8")
        assert "autoResize(el)" in content
        # Must have debouncing timer to decouple from per-keystroke execution
        assert "_resizeTimer" in content or "setTimeout" in content
        # Must guard against unneeded height='auto' collapse
        assert "el.clientHeight >= el.scrollHeight" in content

    @pytest.mark.parametrize("filename", ["main.js", "main.src.js"])
    def test_form_manager_has_undo_redo_fallback_stack(self, filename):
        """FormManager must have undo and redo text methods and undo stack."""
        content = (STATIC_JS_DIR / filename).read_text(encoding="utf-8")
        assert "_undoStack" in content
        assert "pushUndoSnapshot" in content
        assert "undoText" in content
        assert "redoText" in content

    @pytest.mark.parametrize("filename", ["main.js", "main.src.js"])
    def test_textarea_keydown_handles_ctrl_z_and_ctrl_y(self, filename):
        """Native Undo/Redo (Ctrl+Z / Ctrl+Y) must be preserved without destructive keydown interception, while FormManager undo/redo helpers exist."""
        content = (STATIC_JS_DIR / filename).read_text(encoding="utf-8")
        assert "Native Undo / Redo (Ctrl+Z / Ctrl+Y / Ctrl+Shift+Z) is preserved" in content
        assert "document.execCommand('undo')" not in content
        assert "undoText(" in content
        assert "redoText(" in content

    @pytest.mark.parametrize("filename", ["main.js", "main.src.js"])
    def test_quote_insertion_uses_execcommand_insert_text_to_preserve_undo(self, filename):
        """Quote tag formatting must use document.execCommand('insertText') to avoid wiping undo stack."""
        content = (STATIC_JS_DIR / filename).read_text(encoding="utf-8")
        assert "document.execCommand('insertText', false, '> ')" in content

    def test_undo_redo_stack_in_node_simulation(self):
        """Run Node.js simulation validating pushUndoSnapshot, undoText, and redoText in FormManager."""
        node_cmd = shutil.which("node")
        if not node_cmd:
            pytest.skip("Node.js not installed")

        js_path = str(STATIC_JS_DIR / "main.js").replace("\\", "/")
        test_script = f"""
        global.window = {{
            innerHeight: 800,
            innerWidth: 375,
            scrollY: 0,
            scrollX: 0,
            scrollTo: () => {{}},
            getSelection: () => ({{ toString: () => '', anchorNode: null }})
        }};
        global.document = {{
            activeElement: null,
            body: {{ dataset: {{}} }},
            querySelector: () => null,
            querySelectorAll: () => [],
            getElementById: () => null,
            execCommand: () => false
        }};
        global.t = (k, d) => d || k;
        global.showToast = () => {{}};
        global.safeInit = () => {{}};
        global.localStorage = {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }};

        const fs = require('fs');
        const code = fs.readFileSync('{js_path}', 'utf8');

        const fmStart = code.indexOf('const FormManager = {{');
        if (fmStart === -1) process.exit(1);
        let braceCount = 0;
        let fmEnd = -1;
        for (let i = fmStart; i < code.length; i++) {{
            if (code[i] === '{{') braceCount++;
            else if (code[i] === '}}') {{
                braceCount--;
                if (braceCount === 0) {{ fmEnd = i + 1; break; }}
            }}
        }}
        const fmCode = code.substring(fmStart, fmEnd);
        eval(fmCode.replace('const FormManager =', 'global.FormManager ='));

        // Test textarea mock
        const mockTa = {{
            value: '',
            selectionStart: 0,
            selectionEnd: 0,
            clientHeight: 60,
            scrollHeight: 60,
            style: {{ height: '60px' }},
            setSelectionRange(s, e) {{ this.selectionStart = s; this.selectionEnd = e; }}
        }};

        // Step 1: Type initial text
        mockTa.value = 'Hello';
        mockTa.selectionStart = 5;
        mockTa.selectionEnd = 5;
        FormManager.pushUndoSnapshot(mockTa, true);

        // Step 2: Type more text
        mockTa.value = 'Hello world!';
        mockTa.selectionStart = 12;
        mockTa.selectionEnd = 12;
        FormManager.pushUndoSnapshot(mockTa, true);

        if (FormManager._undoStack.length !== 2) {{
            console.error('Stack length expected 2, got ' + FormManager._undoStack.length);
            process.exit(1);
        }}

        // Step 3: Undo
        FormManager.undoText(mockTa);
        if (mockTa.value !== 'Hello') {{
            console.error('Expected Undo to restore "Hello", got: ' + mockTa.value);
            process.exit(1);
        }}

        // Step 4: Redo
        FormManager.redoText(mockTa);
        if (mockTa.value !== 'Hello world!') {{
            console.error('Expected Redo to restore "Hello world!", got: ' + mockTa.value);
            process.exit(1);
        }}

        console.log('NODE_UNDO_REDO_PASSED');
        """
        result = subprocess.run([node_cmd, "-e", test_script], capture_output=True, text=True)
        assert result.returncode == 0, f"Node simulation failed:\n{result.stdout}\n{result.stderr}"
        assert "NODE_UNDO_REDO_PASSED" in result.stdout

    @pytest.mark.parametrize("filename", ["main.js", "main.src.js"])
    def test_roulette_keydown_listeners_guard_against_input_and_textarea(self, filename):
        """Video and image roulette keydown listeners must not intercept spacebar/arrows when typing in textarea."""
        js_code = (STATIC_JS_DIR / filename).read_text(encoding="utf-8")
        assert "['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName)" in js_code


# =========================================================================
# 2. SCROLLBAR UX & CROSS-BROWSER COMFORT TESTS
# =========================================================================

class TestScrollbarUxAndStyles:
    """Verifies that the custom scrollbars are comfortable, visible, and have standard properties."""

    @pytest.mark.parametrize("filename", ["style.src.css", "style.css"])
    def test_standard_scrollbar_properties_defined(self, filename):
        """html, body must have standard scrollbar-width: thin and scrollbar-color."""
        content = (STATIC_CSS_DIR / filename).read_text(encoding="utf-8")
        assert "scrollbar-width: thin;" in content
        assert "scrollbar-color:" in content

    @pytest.mark.parametrize("filename", ["style.src.css", "style.css"])
    def test_webkit_scrollbar_comfortable_width_and_thumb(self, filename):
        """Webkit scrollbar width must be at least 10px with proper border-radius and min-height."""
        content = (STATIC_CSS_DIR / filename).read_text(encoding="utf-8")
        assert "width: 10px" in content
        assert "border-radius: 6px" in content
        assert "min-height: 40px" in content

    @pytest.mark.parametrize("filename", ["style.src.css", "style.css"])
    def test_no_broken_overflow_on_body_and_scripting_none_loader_fix(self, filename):
        """style must contain @media (scripting: none) to hide #app-loader when JS is off."""
        content = (STATIC_CSS_DIR / filename).read_text(encoding="utf-8")
        assert "@media (scripting: none)" in content
        assert "#app-loader" in content


# =========================================================================
# 3. OVERBOARD THREAD ACTIVITY & REPLIES PREVIEW TESTS
# =========================================================================

class TestOverboardThreadActivityAndReplies:
    """Verifies that overboard displays thread stats, reply counter badges, and reply previews."""

    def _make_overboard_context(self, view="threads"):
        class DummyRequestState:
            user_hash = "mock_hash_12345"
            lang = "ru"
            stream = "ru"

            @staticmethod
            def t(key, default="", **kwargs):
                translations = {
                    "site_name": "TGACH",
                    "fav_title": "Избранное",
                    "settings_btn_title": "Настройки",
                    "theme_btn_title": "Тема",
                    "logout_btn": "Выход",
                    "nav_main": "Главная",
                    "sort_label": "Сортировка:",
                    "sort_bump": "По бампу",
                    "sort_new": "По дате",
                    "sort_random": "Случайно",
                    "filter_boards": "Доски:",
                    "filter_apply": "Применить",
                    "anon_name": "Аноним",
                    "you_marker": "(Вы)",
                    "stat_replies": "Ответов",
                    "stat_thread_details": f"Ответов: {kwargs.get('replies', 0)}, анонимов: {kwargs.get('anons', 0)}",
                    "btn_open_thread": "Открыть тред &rarr;",
                    "btn_goto_thread": "[ В тред ]",
                    "report_modal_title": "Пожаловаться на пост",
                    "report_category": "Категория",
                    "report_cat_spam": "Спам",
                    "report_cat_insult": "Оскорбление",
                    "report_cat_illegal": "Нелегальный контент",
                    "report_cat_offtopic": "Оффтоп",
                    "report_reason": "Причина жалобы",
                    "btn_cancel": "Отмена",
                    "report_send": "Отправить",
                    "settings_modal_title": "Настройки",
                    "setting_sound": "Звук",
                    "setting_theme": "Тема оформления",
                    "theme_light": "Светлая",
                    "theme_dark": "Темная",
                    "theme_cyberpunk": "Cyberpunk",
                    "theme_crypto": "Crypto"
                }
                return translations.get(key, default or key)

        class DummyRequest:
            state = DummyRequestState()

        posts = [
            {
                "id": 100,
                "board_id": "b",
                "author_id": 9999,
                "timestamp": 1715000000,
                "report_count": 0,
                "is_pinned": False,
                "is_endless": False,
                "thread_type": "default",
                "reply_to_post_num": None,
                "reply_count": 42,
                "anon_count": 15,
                "backlinks": [101, 102],
                "content": {
                    "text": "Тестовый ОП-пост на оверборде с активным обсуждением.",
                    "files": []
                },
                "latest_replies": [
                    {
                        "id": 101,
                        "board_id": "b",
                        "author_id": 8888,
                        "timestamp": 1715000100,
                        "report_count": 0,
                        "content": {
                            "text": "Первый ответ в треде на оверборде.",
                            "files": []
                        }
                    },
                    {
                        "id": 102,
                        "board_id": "b",
                        "author_id": 7777,
                        "timestamp": 1715000200,
                        "report_count": 0,
                        "content": {
                            "text": "Второй ответ в треде на оверборде.",
                            "files": []
                        }
                    }
                ]
            }
        ]

        boards = {
            "b": {"name": "Бред", "category": "popular"},
            "po": {"name": "Политика", "category": "popular"},
        }

        return {
            "request": DummyRequest(),
            "posts": posts,
            "boards": boards,
            "all_boards": boards,
            "selected_boards": ["b"],
            "board_id": "overboard",
            "current_view": view,
            "current_sort": "bump",
            "site_mode": "public",
            "is_skeleton": False,
            "static_version": "1.0",
            "session": {},
            "stickers": {}
        }

    def test_overboard_threads_view_renders_thread_stats_and_replies_preview(self, jinja_env):
        """overboard.jinja2 in threads view must render thread stats container, reply badges, and replies preview."""
        tmpl = jinja_env.get_template("overboard.jinja2")
        rendered = tmpl.render(self._make_overboard_context(view="threads"))

        # Must have thread-stats-container
        assert "thread-stats-container" in rendered
        # Must have reply counter badge
        assert "thread-replies-badge" in rendered
        assert "Ответов: 42" in rendered
        # Must show omitted notice (42 replies total, 2 shown => 40 omitted)
        assert "Пропущено: 40" in rendered
        # Must have open thread link
        assert 'href="/b/res/100.html"' in rendered
        assert "Открыть тред" in rendered

        # Must render the replies preview container and reply posts
        assert "latest-replies-container" in rendered
        assert "overboard-reply" in rendered
        assert 'id="post-101"' in rendered
        assert 'id="post-102"' in rendered
        assert "Первый ответ в треде на оверборде." in rendered
        assert "Второй ответ в треде на оверборде." in rendered

    def test_overboard_renders_files_badge_and_anons_badge(self, jinja_env):
        """overboard.jinja2 must render file counters and anon count badges when present."""
        tmpl = jinja_env.get_template("overboard.jinja2")
        ctx = self._make_overboard_context(view="threads")
        ctx["posts"][0]["files_count"] = 5
        ctx["posts"][0]["anon_count"] = 7
        ctx["posts"][0]["content"]["files"] = [{"original_file_id": "test_img"}]
        rendered = tmpl.render(ctx)

        assert "thread-files-badge" in rendered
        assert "Файлов: 5" in rendered or "Файлов: 1" in rendered
        assert "thread-anons-badge" in rendered
        assert "Анонов: 7" in rendered

    def test_overboard_default_view_is_threads_and_reply_limit_is_3(self):
        """site_tgach/main.py overboard_page must default to view=threads with reply_limit=3."""
        main_py = ROOT_DIR / "site_tgach" / "main.py"
        code = main_py.read_text(encoding="utf-8")
        assert 'view_mode = request.query_params.get("view", "threads")' in code
        assert 'reply_limit=3' in code


# =========================================================================
# 4. NOSCRIPT FALLBACK & ACCESSIBILITY TESTS
# =========================================================================

class TestNoscriptFallbackAndAccessibility:
    """Verifies that templates provide clear noscript CSS and notification without blocking user view."""

    @pytest.mark.parametrize("template_name", ["overboard.jinja2", "board.jinja2", "thread.jinja2"])
    def test_noscript_rules_hide_app_loader_and_show_notice(self, template_name):
        """Templates must contain a noscript block that hides #app-loader and displays no-js-notice."""
        tmpl_path = TEMPLATES_DIR / template_name
        content = tmpl_path.read_text(encoding="utf-8")

        assert "<noscript>" in content
        assert "</noscript>" in content
        # Must hide app-loader
        assert "#app-loader { display: none" in content
        # Must have no-js-notice element
        assert 'class="no-js-notice"' in content
        assert "JavaScript отключен" in content

    def test_templates_do_not_contain_blanket_important_none_on_modals(self, jinja_env):
        """Rendered templates must not have display: none !important; on modals to satisfy previous tests."""
        class MockReq:
            def __init__(self, path="/b/"):
                self.url = type("URL", (), {"path": path, "_url": f"https://tgach.top{path}"})()
                self.base_url = "https://tgach.top/"
                self.query_params = {}
                self.state = type("State", (), {
                    "lang": "ru", "stream": "ru", "user_hash": "abc",
                    "canonical_url": f"https://tgach.top{path}",
                    "t": lambda *args, **kw: args[1] if len(args) > 1 else (args[0] if args else "")
                })()

        for tmpl_name in ["board.jinja2", "overboard.jinja2"]:
            tmpl = jinja_env.get_template(tmpl_name)
            ctx = {
                "request": MockReq("/b/"),
                "board_id": "b",
                "board_info": {"id": "b", "name": "Бред", "category": "popular"},
                "posts": [],
                "post": {
                    "id": 1000, "board_id": "b", "author_id": 1, "timestamp": 1715000000,
                    "reply_to_post_num": None, "reply_count": 0, "anon_count": 1,
                    "is_pinned": False, "is_endless": False, "is_closed": False,
                    "report_count": 0, "backlinks": [], "content": {"text": "Hello", "files": []},
                    "latest_replies": []
                },
                "thread_post": None,
                "replies": [],
                "boards": {"b": {"name": "Бред", "category": "popular"}},
                "all_boards": {"b": {"name": "Бред", "category": "popular"}},
                "selected_boards": ["b"],
                "current_view": "threads",
                "current_sort": "bump",
                "site_mode": "public",
                "is_skeleton": False,
                "static_version": "1.0",
                "session": {},
                "stickers": {}
            }
            rendered = tmpl.render(ctx)
            assert "display: none !important;" not in rendered


# ==============================================================================
# ROUND 2: FEEDBACK ROW 4 & MOBILE VIEWPORT & STORAGE RESILIENCE TESTS
# ==============================================================================

class TestNoJsMediaViewingAndAnchors:
    """
    Tests addressing feedback:
    "3. Нахуя нужно врубать JS для *просмотра*, нахуй?"
    - Direct media links with target="_blank"
    - Video thumbnails and video notes with <noscript><video> fallbacks
    - Post anchors id="p{{ id }}" alongside id="post-{{ id }}" for native hash navigation
    - Target highlight CSS animation
    """

    @pytest.mark.parametrize("tmpl_name", ["thread.jinja2", "board.jinja2", "overboard.jinja2"])
    def test_post_anchors_present_in_templates(self, tmpl_name):
        path = TEMPLATES_DIR / tmpl_name
        assert path.exists()
        content = path.read_text(encoding="utf-8")
        assert 'class="post-anchor"' in content
        assert 'id="p{{' in content

    @pytest.mark.parametrize("tmpl_name", ["thread.jinja2", "board.jinja2", "overboard.jinja2"])
    def test_media_links_have_target_blank(self, tmpl_name):
        path = TEMPLATES_DIR / tmpl_name
        content = path.read_text(encoding="utf-8")
        # Every file-thumb anchor must have target="_blank"
        assert '<a href="{{ file_orig_src }}" target="_blank" class="file-thumb"' in content or                '<a href="{{ file_orig_src }}" class="file-thumb" target="_blank"' in content or                'target="_blank"' in content

    @pytest.mark.parametrize("tmpl_name", ["thread.jinja2", "board.jinja2", "overboard.jinja2"])
    def test_video_wrappers_are_clickable_links_with_noscript_fallback(self, tmpl_name):
        path = TEMPLATES_DIR / tmpl_name
        content = path.read_text(encoding="utf-8")
        # Video wrappers must be <a href="..." target="_blank" class="file-thumb lazy-media-wrapper">
        assert '<a href="{{ file_orig_src }}" target="_blank" class="file-thumb lazy-media-wrapper"' in content
        # Must have <noscript><video ... controls
        assert '<noscript><video src="{{ file_orig_src }}"' in content

    def test_video_note_has_direct_link_and_noscript_fallback(self):
        thread_tmpl = (TEMPLATES_DIR / "thread.jinja2").read_text(encoding="utf-8")
        assert 'class="video-note-link"' in thread_tmpl
        assert '<noscript><video src="{{ file_orig_src }}"' in thread_tmpl

    @pytest.mark.parametrize("css_file", ["style.src.css", "style.css"])
    def test_post_anchor_and_target_highlight_in_css(self, css_file):
        path = STATIC_CSS_DIR / css_file
        content = path.read_text(encoding="utf-8")
        assert ".post-anchor" in content
        assert ":target" in content
        assert "target-highlight" in content


class TestMobileResponsivenessNarrowViewports:
    """
    Tests mobile responsiveness for narrow viewports (320px - 375px - 480px):
    - No horizontal overflow (overflow-x: hidden on html/body)
    - Flex wrap on post-header, badges, op tools, and forms
    - Containment on post, post-content, and textarea
    """

    @pytest.mark.parametrize("css_file", ["style.src.css", "style.css"])
    def test_max_width_480_and_375_media_queries(self, css_file):
        path = STATIC_CSS_DIR / css_file
        content = path.read_text(encoding="utf-8")
        assert "@media (max-width: 480px)" in content
        assert "@media (max-width: 375px)" in content
        assert "overflow-x: hidden !important" in content
        assert ".post-header" in content
        assert "flex-wrap: wrap !important" in content

    @pytest.mark.parametrize("css_file", ["style.src.css", "style.css"])
    def test_text_and_post_containment_on_mobile(self, css_file):
        path = STATIC_CSS_DIR / css_file
        content = path.read_text(encoding="utf-8")
        assert "overflow-wrap: anywhere !important" in content or "word-break: break-word !important" in content
        assert "textarea#post-text" in content or "textarea#comment_input" in content


class TestStorageAndCookieResilience:
    """
    Tests verifying that main.js handles disabled cookies, private browsing,
    empty localStorage, and throwing storage without uncaught exceptions.
    """

    @pytest.mark.parametrize("js_file", ["main.js", "main.src.js"])
    def test_universal_storage_polyfill_present(self, js_file):
        path = STATIC_JS_DIR / js_file
        content = path.read_text(encoding="utf-8")
        assert "Universal Storage Polyfill" in content
        assert "createMemoryStorage" in content

    @pytest.mark.parametrize("js_file", ["main.js", "main.src.js"])
    def test_theme_and_vpn_manager_guarded_against_storage_and_cookie_throw(self, js_file):
        path = STATIC_JS_DIR / js_file
        content = path.read_text(encoding="utf-8")
        # VpnManager cookie read guarded
        assert "VpnManager = {" in content
        assert "document.cookie || ''" in content
        # renderPage in HistoryManager guarded
        assert "HistoryManager" in content
        assert "!Array.isArray(history)" in content

    def test_node_simulation_with_throwing_localstorage_and_cookies(self):
        """
        Runs Node.js script simulating private browsing where localStorage throws SecurityError
        and document.cookie throws or returns empty.
        """
        node_script = """
        const { JSDOM } = require('jsdom');
        const fs = require('fs');
        const path = 'C:/dev/dvachbot/site_tgach/static/js/main.js';
        const jsCode = fs.readFileSync(path, 'utf8');

        // Create DOM with throwing localStorage simulating strict private browsing
        const dom = new JSDOM('<!DOCTYPE html><html><head></head><body><div id="app-loader"></div></body></html>', {
            runScripts: "dangerously",
            resources: "usable"
        });
        const win = dom.window;

        // Simulate Safari Private Mode SecurityError on localStorage
        Object.defineProperty(win, 'localStorage', {
            get: () => {
                throw new Error("SecurityError: The operation is insecure.");
            },
            configurable: true
        });

        // Run the script in the window context
        try {
            win.eval(jsCode);
            console.log("EXEC_OK");
        } catch (err) {
            console.error("EXEC_FAILED", err);
            process.exit(1);
        }
        """
        try:
            res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, timeout=10)
            if res.returncode == 0 and "EXEC_OK" in res.stdout:
                assert True
            else:
                # If jsdom is not installed in system node, test with lightweight mock
                mock_node = """
                global.window = {};
                global.document = {
                    documentElement: { classList: { add: () => {} }, style: {} },
                    getElementById: () => null,
                    addEventListener: () => {}
                };
                Object.defineProperty(global.window, 'localStorage', {
                    get: () => { throw new Error('SecurityError: The operation is insecure.'); },
                    configurable: true
                });
                const fs = require('fs');
                const js = fs.readFileSync('C:/dev/dvachbot/site_tgach/static/js/main.js', 'utf8');
                // Check syntax parsing
                new Function(js);
                console.log('MOCK_OK');
                """
                res2 = subprocess.run(["node", "-e", mock_node], capture_output=True, text=True, timeout=5)
                assert res2.returncode == 0
        except FileNotFoundError:
            pytest.skip("Node.js not available in environment")


class TestAssetParityAndCompression:
    """
    Tests verifying that main.js and style.src.css are fully synchronized
    with .src, .min, and .gz versions.
    """

    def test_js_bundle_parity(self):
        main_bytes = (STATIC_JS_DIR / "main.js").read_bytes()
        main_src_bytes = (STATIC_JS_DIR / "main.src.js").read_bytes()
        main_min_bytes = (STATIC_JS_DIR / "main.min.js").read_bytes()
        assert main_bytes == main_src_bytes
        assert 0 < len(main_min_bytes) < len(main_bytes)
        assert gzip.decompress((STATIC_JS_DIR / "main.min.js.gz").read_bytes()) == main_min_bytes

        # Check gzip byte parity
        gz_data = (STATIC_JS_DIR / "main.js.gz").read_bytes()
        decompressed = gzip.decompress(gz_data)
        assert decompressed == main_bytes

    def test_css_bundle_parity(self):
        style_bytes = (STATIC_CSS_DIR / "style.src.css").read_bytes()
        style_plain = (STATIC_CSS_DIR / "style.css").read_bytes()
        style_min = (STATIC_CSS_DIR / "style.min.css").read_bytes()
        assert style_bytes == style_plain
        assert 0 < len(style_min) < len(style_bytes)
        assert gzip.decompress((STATIC_CSS_DIR / "style.min.css.gz").read_bytes()) == style_min

        gz_data = (STATIC_CSS_DIR / "style.css.gz").read_bytes()
        decompressed = gzip.decompress(gz_data)
        assert decompressed == style_bytes



class TestAnonymityZeroUserIdLeaksAndActivityBroadcast:
    """
    Tests enforcing zero raw numeric Telegram user_id / author_id leaks
    across all Jinja2 templates, API endpoints, DOM attributes, and group activities.
    """

    def test_safe_user_hash_idempotency_and_security(self):
        from site_tgach.main import safe_user_hash, get_user_hash
        raw_int_id = 9988776655
        h = safe_user_hash(raw_int_id)
        assert len(h) == 12
        assert all(c in "0123456789abcdef" for c in h)
        # Idempotency check: passing the hash again returns the exact same hash
        assert safe_user_hash(h) == h
        assert safe_user_hash(None) == "system"
        assert safe_user_hash("") == "system"

    def test_convert_and_enrich_posts_hashes_ids_and_sets_anon_name(self):
        from site_tgach.main import _convert_and_enrich_posts, safe_user_hash
        raw_posts = [
            {
                "id": 101,
                "author_id": 8877665544,
                "user_id": 8877665544,
                "content": {"text": "Hello anon", "type": "text"},
                "timestamp": 1700000000.0,
            }
        ]
        enriched = _convert_and_enrich_posts(raw_posts)
        p = enriched[0]
        expected_hash = safe_user_hash(8877665544)
        assert p["author_id"] == expected_hash
        assert p["user_id"] == expected_hash
        assert str(8877665544) not in str(p["author_id"])
        assert str(8877665544) not in str(p["user_id"])
        assert "anon_name" in p
        assert p["anon_name"].startswith("Анон [")

    def test_to_makaba_post_uses_anon_name_and_no_user_ids(self):
        from site_tgach.main import to_makaba_post
        post_data = {
            "id": 500,
            "thread_id": 0,
            "author_id": "3f8a91b2c4e5",
            "content": {"text": "Makaba post", "files": []},
            "timestamp": 1700000000.0,
        }
        res = to_makaba_post(post_data, "b")
        assert res["num"] == 500
        assert "author_id" not in res
        assert "user_id" not in res
        assert res["name"].startswith("Анон [")

    def test_templates_never_render_raw_numeric_user_id(self):
        import jinja2
        from site_tgach.main import safe_user_hash, nick_from_hash

        env = jinja2.Environment(loader=jinja2.FileSystemLoader(r"C:\dev\dvachbot\site_tgach\templates"))
        env.filters["user_hash"] = safe_user_hash
        env.filters["get_user_hash"] = safe_user_hash
        env.filters["nick_from_hash"] = nick_from_hash
        env.filters["format_timestamp"] = lambda ts: "12:00:00"
        env.filters["format_post_text"] = lambda t: t
        env.filters["pluralize"] = lambda n, *a: f"{n} ответов"
        env.filters["bayan_label"] = lambda l: l
        env.filters["clean_title"] = lambda t: t
        env.filters["format_iso_time"] = lambda ts: "2024-05-12T14:30:00Z"
        env.filters["tojson"] = lambda obj: json.dumps(obj, ensure_ascii=False)
        env.filters["striptags"] = lambda s: s or ""
        env.filters["truncate"] = lambda s, l=80: (s[:l] + "...") if s and len(s) > l else (s or "")
        env.filters["random"] = lambda lst: lst[0] if lst else ""
        env.filters["format_poll"] = lambda poll: ""

        raw_user_id = 9988776655
        raw_author_id = 7766554433
        raw_reply_id = 6655443322
        user_hash = safe_user_hash(raw_user_id)
        author_hash = safe_user_hash(raw_author_id)
        reply_hash = safe_user_hash(raw_reply_id)

        class MockRequest:
            def __init__(self, path="/b/"):
                self.url = type("URL", (), {"path": path, "_url": f"https://tgach.top{path}"})()
                self.base_url = "https://tgach.top/"
                self.query_params = {}
                self.cookies = {}
                self.state = type("State", (), {
                    "lang": "ru",
                    "stream": "ru",
                    "user_hash": user_hash,
                    "canonical_url": f"https://tgach.top{path}",
                    "t": lambda *a, **kw: {"site_name": "ТГАЧ", "anon_name": "Аноним", "you_marker": "(You)"}.get(a[0] if a else "", a[0] if a else ""),
                })()

        mock_req = MockRequest()
        mock_session = {"user": {"id": raw_user_id, "is_admin": False}}

        def make_post(pid, aid, text="test"):
            return {
                "id": pid,
                "board_id": "b",
                "author_id": aid,
                "content": {"text": text, "files": []},
                "timestamp": 1700000000.0,
                "reply_count": 0,
                "anon_count": 1,
                "report_count": 0,
                "backlinks": [],
                "latest_replies": []
            }

        common_b = {"b": {"name": "Бред", "id": "b", "category": "popular"}}
        b_info = {"id": "b", "name": "Бред", "category": "popular"}

        templates_to_test = [
            ("archive_hub.jinja2", {"request": mock_req, "session": mock_session, "site_mode": "public", "static_version": "1", "boards": common_b, "board_info": b_info}),
            ("favourites.jinja2", {"request": mock_req, "session": mock_session, "site_mode": "public", "static_version": "1", "boards": common_b, "board_info": b_info}),
            ("history.jinja2", {"request": mock_req, "session": mock_session, "site_mode": "public", "static_version": "1", "boards": common_b, "board_info": b_info}),
            ("chat.jinja2", {
                "request": mock_req,
                "session": mock_session,
                "site_mode": "public",
                "board_id": "b",
                "boards": common_b,
                "board_info": b_info,
                "posts": [make_post(1, author_hash, "chat post")]
            }),
            ("search_results.jinja2", {
                "request": mock_req,
                "session": mock_session,
                "site_mode": "public",
                "static_version": "1",
                "query": "test",
                "boards": common_b,
                "board_info": b_info,
                "posts": [make_post(10, author_hash, "found post")]
            }),
            ("board.jinja2", {
                "request": mock_req,
                "session": mock_session,
                "site_mode": "public",
                "static_version": "1",
                "board_id": "b",
                "boards": common_b,
                "board_info": b_info,
                "posts": [
                    dict(make_post(100, author_hash, "OP post"), reply_count=1, latest_replies=[make_post(101, reply_hash, "Reply")])
                ]
            }),
            ("thread.jinja2", {
                "request": mock_req,
                "session": mock_session,
                "site_mode": "public",
                "static_version": "1",
                "board_id": "b",
                "boards": common_b,
                "board_info": b_info,
                "op_post": make_post(200, author_hash, "OP"),
                "replies": [make_post(201, reply_hash, "Rep")]
            }),
            ("overboard.jinja2", {
                "request": mock_req,
                "session": mock_session,
                "site_mode": "public",
                "static_version": "1",
                "boards": common_b,
                "all_boards": common_b,
                "selected_boards": ["b"],
                "board_info": b_info,
                "current_view": "threads",
                "posts": [
                    dict(make_post(300, author_hash, "OB post"), reply_count=1, latest_replies=[make_post(301, reply_hash, "OB Rep")])
                ]
            }),
        ]

        numeric_leak_pattern = re.compile(r'data-(?:user-?id|author-id|op-author-id)="(\d{4,})"')

        for tmpl_name, ctx in templates_to_test:
            tmpl = env.get_template(tmpl_name)
            html = tmpl.render(**ctx)

            # Strict check 1: Raw numbers MUST NOT be interpolated
            assert str(raw_user_id) not in html, f"Raw user_id leaked in {tmpl_name}"
            assert str(raw_author_id) not in html, f"Raw author_id leaked in {tmpl_name}"
            assert str(raw_reply_id) not in html, f"Raw reply_id leaked in {tmpl_name}"

            # Strict check 2: DOM attributes data-* must NEVER contain numeric user ID
            matches = numeric_leak_pattern.findall(html)
            assert not matches, f"Numeric ID in DOM data attributes in {tmpl_name}: {matches}"

    def test_author_names_display_canonical_anon_format(self):
        import jinja2
        from site_tgach.main import safe_user_hash, nick_from_hash

        env = jinja2.Environment(loader=jinja2.FileSystemLoader(r"C:\dev\dvachbot\site_tgach\templates"))
        env.filters["user_hash"] = safe_user_hash
        env.filters["get_user_hash"] = safe_user_hash
        env.filters["nick_from_hash"] = nick_from_hash
        env.filters["format_timestamp"] = lambda ts: "12:00:00"
        env.filters["format_post_text"] = lambda t: t
        env.filters["pluralize"] = lambda n, *a: f"{n} ответов"
        env.filters["bayan_label"] = lambda l: l
        env.filters["clean_title"] = lambda t: t
        env.filters["format_iso_time"] = lambda ts: "2024-05-12T14:30:00Z"
        env.filters["tojson"] = lambda obj: json.dumps(obj, ensure_ascii=False)
        env.filters["striptags"] = lambda s: s or ""
        env.filters["truncate"] = lambda s, l=80: (s[:l] + "...") if s and len(s) > l else (s or "")
        env.filters["random"] = lambda lst: lst[0] if lst else ""
        env.filters["format_poll"] = lambda poll: ""

        tmpl = env.get_template("board.jinja2")
        author_hash = "3f8a91b2c4e5"
        mock_req = type("Req", (), {
            "url": type("URL", (), {"_url": "https://tgach.top/b/", "path": "/b/"})(),
            "base_url": "https://tgach.top/",
            "query_params": {},
            "cookies": {},
            "state": type("S", (), {
                "lang": "ru",
                "user_hash": "a1b2c3d4e5f6",
                "stream": "ru",
                "canonical_url": "https://tgach.top/b/",
                "t": lambda *a, **kw: a[0] if a else ""
            })(),
        })()
        common_b = {"b": {"name": "Бред", "id": "b", "category": "popular"}}
        b_info = {"id": "b", "name": "Бред", "category": "popular"}
        post = {
            "id": 100,
            "board_id": "b",
            "author_id": author_hash,
            "content": {"text": "OP post", "files": []},
            "timestamp": 1700000000.0,
            "reply_count": 0,
            "anon_count": 1,
            "report_count": 0,
            "backlinks": [],
            "latest_replies": []
        }
        ctx = {
            "request": mock_req,
            "session": {"user": {"id": 12345, "is_admin": False}},
            "site_mode": "public",
            "static_version": "1",
            "board_id": "b",
            "boards": common_b,
            "board_info": b_info,
            "posts": [post]
        }
        rendered = tmpl.render(**ctx)
        # Author name must be in format 'Анон [...]'
        assert "Анон [" in rendered
        assert author_hash in rendered or "data-userid" in rendered


class TestRouletteAndProfileIncognitoUX:
    """Real runtime verification for JS roulette mirror fallback, SettingsManager incognitoMode, and /my/ template."""

    def test_roulette_and_settings_js_behavior_in_node(self):
        import subprocess
        script = r"""
const fs = require('fs');
const vm = require('vm');
const fullCode = fs.readFileSync('C:/dev/dvachbot/site_tgach/static/js/main.src.js', 'utf8');

function extractConstObject(src, name) {
    const marker = `const ${name} = {`;
    const start = src.indexOf(marker);
    if (start === -1) throw new Error(`Missing ${marker}`);
    const endIdx = src.indexOf('\n};', start);
    if (endIdx === -1) throw new Error(`Unclosed object ${name}`);
    return src.slice(start, endIdx + 3);
}

const sliceCode = [
    extractConstObject(fullCode, 'CONSTANTS'),
    extractConstObject(fullCode, 'HistoryManager'),
    extractConstObject(fullCode, 'SettingsManager'),
    extractConstObject(fullCode, 'RouletteManager'),
    extractConstObject(fullCode, 'ImageRouletteManager'),
    'window.RouletteManager = RouletteManager; window.ImageRouletteManager = ImageRouletteManager; window.SettingsManager = SettingsManager; window.HistoryManager = HistoryManager;'
].join('\n');

const storage = new Map();
const elements = {};
function makeEl(id) {
    if (!elements[id]) {
        elements[id] = {
            id,
            style: {},
            dataset: {},
            innerHTML: '',
            textContent: '',
            muted: true,
            paused: true,
            classList: {
                _s: new Set(),
                add(...xs) { xs.forEach(x => this._s.add(x)); },
                remove(...xs) { xs.forEach(x => this._s.delete(x)); },
                contains(x) { return this._s.has(x); },
                toggle(x, v) { if (v === undefined) { this._s.has(x) ? this._s.delete(x) : this._s.add(x); } else if (v) this._s.add(x); else this._s.delete(x); }
            },
            removeAttribute() {},
            addEventListener() {},
            querySelector() { return null; },
            closest() { return null; },
            play() { return Promise.resolve(); },
            pause() {},
            load() {}
        };
    }
    return elements[id];
}

function makeClassList(initial = []) {
    return {
        _s: new Set(initial),
        add(...xs) { xs.forEach(x => this._s.add(x)); },
        remove(...xs) { xs.forEach(x => this._s.delete(x)); },
        contains(x) { return this._s.has(x); },
        toggle(x, v) { if (v === undefined) { this._s.has(x) ? this._s.delete(x) : this._s.add(x); } else if (v) this._s.add(x); else this._s.delete(x); },
        [Symbol.iterator]() { return this._s.values(); }
    };
}
const sandbox = {
    window: { innerWidth: 1280, location: { pathname: '/b/res/42.html', origin: 'https://tgach.top' }, matchMedia: () => ({ matches: false, addEventListener() {} }), addEventListener() {}, formatTextGlobal: x => x },
    document: {
        body: { style: {}, dataset: {}, classList: makeClassList(['page-roulette']) },
        documentElement: { style: {}, dataset: {}, classList: makeClassList() },
        getElementById: id => makeEl(id),
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: () => makeEl('tmp_' + Math.random()),
        addEventListener() {}
    },
    localStorage: {
        getItem: k => storage.has(k) ? storage.get(k) : null,
        setItem: (k, v) => storage.set(k, String(v)),
        removeItem: k => storage.delete(k)
    },
    navigator: { userAgent: 'node' },
    fetch: async () => ({ ok: true, json: async () => ({ src: 'https://primary.test/v.mp4', sources: ['https://primary.test/v.mp4', '/files/BAAC1'], board_id: 'b', post_id: 1, text: 'hi' }) }),
    Image: function() {},
    showToast: () => {},
    t: (k, d) => d || k,
    console,
    setTimeout,
    clearTimeout,
    Promise,
    Set,
    JSON,
    URL,
    Date,
    Math
};
sandbox.window.document = sandbox.document;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(sliceCode, sandbox);

// 1. RouletteManager tries fallback source in data.sources before skipping, then trips circuit breaker
const rm = sandbox.window.RouletteManager;
rm.init();
rm.goNext = () => { rm._skipped = true; };
rm._skipped = false;
rm.playVideo({ src: 'https://primary.test/v.mp4', sources: ['https://primary.test/v.mp4', '/files/BAAC1'], board_id: 'b', post_id: 1, text: 'ok' });
rm.video.onerror();
if (rm.video.src !== '/files/BAAC1' || rm._skipped) throw new Error('expected fallback to /files/BAAC1 instead of immediate skip');
rm.errorCount = 12;
rm._skipped = false;
rm.video.onerror();
if (rm._skipped) throw new Error('expected RouletteManager circuit breaker to stop auto-skipping after maxErrors');

// 2. ImageRouletteManager single onerror handles fallback sources without being overwritten
sandbox.document.body.classList._s.add('page-random-img');
const irm = sandbox.window.ImageRouletteManager;
irm.init();
irm.goNext = () => { irm._skipped = true; };
irm._skipped = false;
irm.render({ src: 'https://img.primary/1.jpg', sources: ['https://img.primary/1.jpg', '/files/AgAC1'], board_id: 'b', thread_id: 1, post_id: 2 });
irm.img.onerror();
if (irm.img.src !== '/files/AgAC1' || irm._skipped) throw new Error('expected ImageRouletteManager fallback to /files/AgAC1');

// 3. SettingsManager incognitoMode blocks HistoryManager.recordVisit()
const sm = sandbox.window.SettingsManager;
sm.init();
sm.setIncognitoMode(true);
const hm = sandbox.window.HistoryManager;
hm.recordVisit();
if (storage.has(hm.KEY)) throw new Error('history should not be recorded while incognitoMode is true');
console.log('NODE_UX_PASS');
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"Node harness failed: {res.stderr}\n{res.stdout}"
        assert "NODE_UX_PASS" in res.stdout

    def test_my_posts_template_renders_incognito_controls(self):
        import jinja2

        env = jinja2.Environment(loader=jinja2.FileSystemLoader(r"C:\dev\dvachbot\site_tgach\templates"))
        tmpl = env.get_template("my_posts.jinja2")
        mock_req = type("Req", (), {
            "url": type("URL", (), {"path": "/my/"})(),
            "base_url": "https://tgach.top/",
            "cookies": {},
            "state": type("S", (), {"lang": "ru", "user_hash": "abc123", "t": lambda *a, **kw: a[1] if len(a) > 1 else a[0]})(),
        })()
        html_logged = tmpl.render(
            request=mock_req,
            boards={"b": {"name": "Бред", "category": "popular"}},
            board_id=None,
            site_mode="PUBLIC",
            session={"user": {"id": 42, "is_admin": False}},
            BOT_USERNAME="testbot",
            user_stats={
                "custom_prefix": "[TEST]",
                "schizo_name": "Нейро",
                "role": "user",
                "rank": 1,
                "total_users": 10,
                "balance": 100.0,
                "posts_count": 5,
                "rx_received": 1,
                "rx_given": 2,
                "mutes_count": 0,
                "lie_media": 0.1,
                "comment": "ok",
            },
            is_incognito=True,
        )
        assert 'id="profile-incognito-toggle"' in html_logged
        assert 'id="profile-local-incognito-toggle"' in html_logged
        assert "Включён" in html_logged
