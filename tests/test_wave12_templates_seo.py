"""Wave 12 tests for site_tgach/templates SEO, Mobile HIG viewport, and stylesheet hygiene."""

from pathlib import Path
import re
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = REPO_ROOT / "site_tgach" / "templates"

PUBLIC_SEO_TEMPLATES = (
    "about.jinja2",
    "archive_chat.jinja2",
    "archive_hub.jinja2",
    "archive_threads.jinja2",
    "board.jinja2",
    "board_hub.jinja2",
    "catalog.jinja2",
    "chat.jinja2",
    "faq.jinja2",
    "gallery.jinja2",
    "game_abu.jinja2",
    "index.jinja2",
    "landing.jinja2",
    "newspaper.jinja2",
    "overboard.jinja2",
    "random_img.jinja2",
    "roulette.jinja2",
    "rules.jinja2",
    "search_results.jinja2",
    "tags_index.jinja2",
    "thread.jinja2",
    "useful.jinja2",
)

NON_SEO_TEMPLATES = (
    "admin.jinja2",
    "error.jinja2",
    "favourites.jinja2",
    "history.jinja2",
    "login.jinja2",
    "my_posts.jinja2",
    "my_replies.jinja2",
    "stats_dashboard.jinja2",
)


def _jinja_templates() -> list[Path]:
    return sorted(TEMPLATES_DIR.glob("*.jinja2"))


def _all_templates() -> list[Path]:
    return sorted(
        list(TEMPLATES_DIR.glob("*.jinja2")) + list(TEMPLATES_DIR.glob("*.html"))
    )


def _make_request(path: str, canonical_url: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        url=f"https://tgach.top{path}",
        base_url="https://tgach.top/",
        state=SimpleNamespace(
            lang="ru",
            site_name="ТГАЧ",
            user_hash="test_hash",
            is_lockdown=False,
            canonical_url=canonical_url,
            t=lambda key, default=None, **kwargs: default or key,
        ),
    )


def test_all_jinja_templates_parse_without_syntax_errors():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    files = _jinja_templates()
    assert len(files) == 30, f"Expected 30 .jinja2 templates, got {len(files)}"
    for tpl_path in files:
        source = tpl_path.read_text(encoding="utf-8")
        env.parse(source, name=tpl_path.name)


def test_no_raw_style_css_links_in_templates():
    raw_css_link_re = re.compile(
        r"""<link\b[^>]*href=["'][^"']*(?<!\.min)\.css(?:\?[^"']*)?["']""",
        re.IGNORECASE,
    )
    for tpl_path in _all_templates():
        content = tpl_path.read_text(encoding="utf-8")
        matches = raw_css_link_re.findall(content)
        assert not matches, f"Raw non-minified CSS link in {tpl_path.name}: {matches}"


def test_admin_and_login_use_minified_stylesheet():
    for name in ("admin.jinja2", "login.jinja2"):
        content = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert "/static/css/style.min.css?v={{ static_version }}" in content


def test_all_templates_have_single_resizes_content_viewport():
    viewport_re = re.compile(r"""<meta\s+name=["']viewport["']\s+content=["']([^"']+)["']""", re.IGNORECASE)
    files = _all_templates()
    assert len(files) == 31, f"Expected 31 total templates, got {len(files)}"
    for tpl_path in files:
        content = tpl_path.read_text(encoding="utf-8")
        matches = viewport_re.findall(content)
        assert len(matches) == 1, f"{tpl_path.name} has {len(matches)} viewport meta tags"
        vp = matches[0]
        assert "width=device-width" in vp, f"{tpl_path.name} missing width=device-width"
        assert "initial-scale=1.0" in vp, f"{tpl_path.name} missing initial-scale=1.0"
        assert "interactive-widget=resizes-content" in vp, (
            f"{tpl_path.name} missing interactive-widget=resizes-content: {vp}"
        )


def test_no_relative_og_or_twitter_images():
    img_meta_re = re.compile(
        r"""<meta\b[^>]+(?:property=["']og:image["']|name=["']twitter:image["'])[^>]*content=["']([^"']+)["']""",
        re.IGNORECASE,
    )
    for tpl_path in _all_templates():
        content = tpl_path.read_text(encoding="utf-8")
        assert 'og:image" content="/static/' not in content, f"Relative og:image in {tpl_path.name}"
        assert 'twitter:image" content="/static/' not in content, f"Relative twitter:image in {tpl_path.name}"
        for url in img_meta_re.findall(content):
            if "{{" in url:
                continue
            assert url.startswith(("https://", "http://")), (
                f"Non-absolute social image URL in {tpl_path.name}: {url}"
            )


def test_public_templates_have_twitter_card_and_single_canonical():
    canonical_re = re.compile(r"""<link\b[^>]*rel=["']canonical["']""", re.IGNORECASE)
    twitter_card_re = re.compile(
        r"""<meta\b[^>]*name=["']twitter:card["'][^>]*content=["']summary(?:_large_image)?["']""",
        re.IGNORECASE,
    )
    for name in PUBLIC_SEO_TEMPLATES:
        content = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
        canonicals = canonical_re.findall(content)
        assert len(canonicals) == 1, f"{name} expected 1 canonical link, found {len(canonicals)}"
        assert twitter_card_re.search(content), f"{name} missing twitter:card meta tag"

    for name in NON_SEO_TEMPLATES:
        content = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert not canonical_re.findall(content), f"Non-SEO template {name} should not define canonical"


def test_no_safe_filter_in_templates():
    safe_re = re.compile(r"\|\s*safe\b")
    for tpl_path in _all_templates():
        content = tpl_path.read_text(encoding="utf-8")
        assert not safe_re.search(content), f"Unsafe |safe filter found in {tpl_path.name}"


@pytest.mark.parametrize(
    "name,extra_ctx",
    [
        ("about.jinja2", {"session": {"user": None}, "site_mode": "PUBLIC", "static_version": "1"}),
        ("archive_hub.jinja2", {"session": {"user": None}, "site_mode": "PUBLIC", "static_version": "1"}),
        ("archive_threads.jinja2", {"threads": [], "boards": {}, "page": 1, "has_next": False, "static_version": "1"}),
        ("faq.jinja2", {"session": {"user": None}, "site_mode": "PUBLIC", "static_version": "1"}),
        ("gallery.jinja2", {"op_post_num": 42, "board_id": "b", "media_items": [], "session": {"user": None}, "site_mode": "PUBLIC", "static_version": "1"}),
        ("landing.jinja2", {"static_version": "1"}),
        ("rules.jinja2", {"static_version": "1"}),
        ("useful.jinja2", {"static_version": "1"}),
    ],
)
def test_rendered_public_templates_emit_absolute_og_and_guarded_canonical(name, extra_ctx):
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    tpl = env.get_template(name)

    html_with_canonical = tpl.render(
        request=_make_request("/sample/", canonical_url="https://tgach.top/sample/"),
        **extra_ctx,
    )
    assert '<link rel="canonical" href="https://tgach.top/sample/">' in html_with_canonical
    assert '<meta property="og:image" content="https://tgach.top/static/logo.png">' in html_with_canonical
    assert '<meta name="twitter:card" content="summary">' in html_with_canonical
    assert "interactive-widget=resizes-content" in html_with_canonical

    html_without_canonical = tpl.render(
        request=_make_request("/sample/", canonical_url=None),
        **extra_ctx,
    )
    assert 'rel="canonical"' not in html_without_canonical
