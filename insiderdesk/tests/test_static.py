"""The terminal's static files: CSP-clean markup, safe scripts, local assets only, a small payload."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

import pytest
from fastapi.testclient import TestClient

from insiderdesk.config import STATIC_DIR
from insiderdesk.web import create_app
from insiderdesk.web.app import CSP

BUDGET_BYTES = 700_000
TEXT_SUFFIXES = {".html", ".css", ".js", ".svg"}
CONTENT_TYPES = {
    ".css": "text/css",
    ".js": ("text/javascript", "application/javascript"),
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".html": "text/html",
}
# The only absolute URLs allowed: XML namespace names, which are identifiers and are never fetched.
NAMESPACES = {"http://www.w3.org/2000/svg", "http://www.w3.org/1999/xlink"}
# Ways to turn a string into markup or code. Every API string must reach the page as text.
FORBIDDEN_JS = {
    "innerHTML": re.compile(r"\binnerHTML\b"),
    "outerHTML": re.compile(r"\bouterHTML\b"),
    "insertAdjacentHTML": re.compile(r"\binsertAdjacentHTML\b"),
    "document.write": re.compile(r"\bdocument\s*\.\s*write(?:ln)?\b"),
    "eval": re.compile(r"(?<![\w.$])eval\s*\("),
    "new Function": re.compile(r"\bnew\s+Function\b"),
    "Function(": re.compile(r"(?<![\w.$])Function\s*\("),
    "string timer": re.compile(r"\bset(?:Timeout|Interval)\s*\(\s*[\"'`]"),
    "createContextualFragment": re.compile(r"\bcreateContextualFragment\b"),
    "parseFromString": re.compile(r"\bparseFromString\b"),
    "srcdoc": re.compile(r"\bsrcdoc\b"),
}
LEFTOVERS = re.compile(r"\bconsole\s*\.\s*(?:log|debug|info|trace|dir)\b|\bdebugger\b|\bTODO\b|\bFIXME\b")
JS_IMPORT = re.compile(r"""\bimport\s*(?:\(\s*|[^"'();]*?\bfrom\s*)?["']([^"']+)["']""", re.S)
CSS_URL = re.compile(r"""url\(\s*["']?([^"')]+)["']?\s*\)|@import\s+["']([^"']+)["']""")
ABSOLUTE_URL = re.compile(r"""(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s"'<>)]*""")
# What is left of a script once its comments are gone (the lookbehind keeps "https://" whole).
JS_COMMENT = re.compile(r"/\*.*?\*/|(?<![:\"'])//[^\n]*", re.S)
# A sink spelled in pieces ("inner" + "HTML"), a policy that could let markup through, or the
# Trusted Types API itself: no script needs any of them.
SINK_PIECES = re.compile(r"HTML|srcdoc|createPolicy|trustedTypes")
# Turning a number into text by hand: it can read "-5" or "$-5.95" (a hyphen for the minus sign) or
# "NaN". format.js alone does it, with a dash for a missing value and a true minus sign (U+2212).
HAND_FORMATTED = re.compile(
    r"\.(?:toFixed|toPrecision|toLocaleString)\s*\(|\bIntl\s*\.\s*NumberFormat\b|\u2212"
)
PANELS = ("funnel", "bots", "tape", "signals", "briefs", "kills", "lag", "paper", "whales", "rubric")
WAITING = "Waiting for the desk — nothing loaded yet."
FILTERS = {"tape-source", "tape-q", "sig-kind", "sig-fate", "sig-history"}
CSS_COLOUR = re.compile(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;")
# WCAG 2: text and the labels drawn inside fills need 4.5:1, graphic marks 3:1.
TEXT_INKS = ("ink", "ink-2", "ink-3", "kept-ink", "attn-ink")
MARKS = ("kept", "kept-dim", "killed", "attn", "track-edge")
LABELS = (("ink", "kept-dim"), ("ink", "killed"), ("ink-on-fill", "kept"), ("ink-on-attn", "attn"))


class _Page(HTMLParser):
    """Collect what the checks need from index.html: tags with attributes, and inline text in scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.inline_script = False
        self.style_elements = 0
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name.lower(): value or "" for name, value in attrs}
        self.tags.append((tag, attributes))
        if tag == "script":
            self._in_script = True
            if "src" not in attributes:
                self.inline_script = True
        elif tag == "style":
            self.style_elements += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline_script = True


def _page() -> _Page:
    parser = _Page()
    parser.feed((STATIC_DIR / "index.html").read_text(encoding="utf-8"))
    return parser


def _files(*suffixes: str) -> list[Path]:
    return sorted(p for p in STATIC_DIR.rglob("*") if p.is_file() and (not suffixes or p.suffix in suffixes))


def _url_of(path: Path) -> str:
    return "/static/" + path.relative_to(STATIC_DIR).as_posix()


def _resolve(base_url: str, ref: str) -> str:
    """The absolute path a reference points at, as the browser would resolve it from ``base_url``."""
    if ref.startswith("/"):
        return ref
    parts: list[str] = []
    for part in (PurePosixPath(base_url).parent / ref).parts:
        if part == "..":
            parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    return "/" + "/".join(p for p in parts if p != "/")


def _references() -> dict[str, set[str]]:
    """Every local URL the page loads, mapped to the files that reference it."""
    refs: dict[str, set[str]] = {}

    def add(url: str, source: str) -> None:
        refs.setdefault(url.split("#")[0].split("?")[0], set()).add(source)

    for tag, attrs in _page().tags:
        if tag == "link" and "href" in attrs:
            add(attrs["href"], "index.html")
        if tag == "script" and "src" in attrs:
            add(attrs["src"], "index.html")
    for css in _files(".css"):
        for match in CSS_URL.finditer(css.read_text(encoding="utf-8")):
            ref = match.group(1) or match.group(2)
            if not ref.startswith("data:"):
                add(_resolve(_url_of(css), ref), css.name)
    for js in _files(".js"):
        for match in JS_IMPORT.finditer(js.read_text(encoding="utf-8")):
            add(_resolve(_url_of(js), match.group(1)), js.name)
    return refs


def _theme_colours() -> dict[str, dict[str, str]]:
    """The hex colour tokens of each theme block in tokens.css."""
    css = (STATIC_DIR / "css" / "tokens.css").read_text(encoding="utf-8")

    def block(selector: str) -> dict[str, str]:
        start = css.index(selector + " {")
        return dict(CSS_COLOUR.findall(css[start : css.index("}", start)]))

    return {
        "dark": block(":root"),
        "light": block(':root[data-theme="light"]'),
        "system light": block(':root:where(:not([data-theme="dark"]))'),
    }


def _contrast(first: str, second: str) -> float:
    """The WCAG 2 contrast ratio of two #rrggbb colours."""

    def luminance(colour: str) -> float:
        channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.fixture
def client(settings, store):
    # 127.0.0.1 is a name the terminal answers to (TestClient's default, testserver, gets 400)
    return TestClient(create_app(settings, store), base_url="http://127.0.0.1")


def test_the_page_has_no_inline_script_style_or_event_handlers():
    page = _page()
    assert not page.inline_script, "every script must be a file under /static"
    assert page.style_elements == 0, "no <style> element; styles live in /static/css"
    for tag, attrs in page.tags:
        assert "style" not in attrs, f"<{tag}> carries a style attribute"
        handlers = [name for name in attrs if name.startswith("on")]
        assert not handlers, f"<{tag}> carries inline handlers {handlers}"
        for name in ("href", "src", "action", "formaction"):
            assert not attrs.get(name, "").strip().lower().startswith("javascript:"), f"<{tag} {name}>"


def test_the_root_serves_the_page_with_the_security_headers(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-security-policy"] == CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "<main" in response.text and 'id="desk-status"' in response.text


def test_every_referenced_asset_exists_and_is_served_with_its_type_and_the_csp(client):
    refs = _references()
    assert refs, "the page references no assets"
    for url, sources in sorted(refs.items()):
        assert url.startswith("/static/"), f"{url} (from {sorted(sources)}) is not a local static file"
        path = STATIC_DIR / url.removeprefix("/static/")
        assert path.is_file(), f"{url} (from {sorted(sources)}) does not exist"
        response = client.get(url)
        assert response.status_code == 200, url
        expected = CONTENT_TYPES[path.suffix]
        assert response.headers["content-type"].split(";")[0].strip() in (
            expected if isinstance(expected, tuple) else (expected,)
        ), f"{url} is served as {response.headers['content-type']}"
        assert response.headers["content-security-policy"] == CSP, url
        assert response.headers["x-content-type-options"] == "nosniff", url


def test_every_static_file_is_used_and_every_font_ships_with_its_licence():
    used = {STATIC_DIR / url.removeprefix("/static/") for url in _references()}
    used.add(STATIC_DIR / "index.html")
    for path in _files():
        if path.suffix == ".txt":
            continue
        assert path in used, f"{_url_of(path)} is not loaded by the page"
    fonts = _files(".woff2")
    assert fonts, "the terminal ships its own fonts"
    for font in fonts:
        licences = list(font.parent.glob("OFL*.txt"))
        assert licences, f"{font.name} has no licence next to it"
        assert any("SIL OPEN FONT LICENSE" in p.read_text(encoding="utf-8").upper() for p in licences)


@pytest.mark.parametrize("name", sorted(FORBIDDEN_JS))
def test_scripts_never_turn_strings_into_markup_or_code(name):
    pattern = FORBIDDEN_JS[name]
    offenders = [
        f"{_url_of(js)}:{text.count(chr(10), 0, match.start()) + 1}"
        for js in _files(".js")
        for text in [js.read_text(encoding="utf-8")]
        for match in pattern.finditer(text)
    ]
    assert not offenders, f"{name} appears in {offenders}"


def test_no_script_spells_a_sink_in_pieces():
    """Bracket notation hides a sink from the patterns above (el["inner" + "HTML"]). The page's
    Trusted Types policy makes such a sink throw at run time; no script needs those words at all."""
    offenders = [
        f"{_url_of(js)}: {match.group(0)}"
        for js in _files(".js")
        for match in SINK_PIECES.finditer(JS_COMMENT.sub("", js.read_text(encoding="utf-8")))
    ]
    assert not offenders, f"sink pieces in {offenders}"


def test_numbers_become_text_only_in_format_js():
    offenders = [
        f"{_url_of(js)}: {match.group(0)}"
        for js in _files(".js")
        if js.name != "format.js"
        for match in HAND_FORMATTED.finditer(JS_COMMENT.sub("", js.read_text(encoding="utf-8")))
    ]
    assert not offenders, f"numbers formatted outside format.js: {offenders}"


def test_the_page_requires_trusted_types_before_any_script_runs():
    page = _page()
    policies = [
        (i, attrs["content"])
        for i, (tag, attrs) in enumerate(page.tags)
        if tag == "meta" and attrs.get("http-equiv", "").lower() == "content-security-policy"
    ]
    assert len(policies) == 1, "index.html carries one policy of its own, in a meta element"
    at, policy = policies[0]
    directives = {part.split()[0]: part.split()[1:] for part in policy.split(";") if part.strip()}
    assert directives == {"require-trusted-types-for": ["'script'"], "trusted-types": ["'none'"]}
    first_script = next(i for i, (tag, _) in enumerate(page.tags) if tag == "script")
    assert at < first_script, "the policy must be in force before the first script loads"


def test_no_debugging_leftovers_in_the_static_files():
    for path in _files(*TEXT_SUFFIXES):
        found = LEFTOVERS.findall(path.read_text(encoding="utf-8"))
        assert not found, f"{_url_of(path)} contains {found}"


def test_no_static_file_names_an_outside_host():
    for path in _files(*TEXT_SUFFIXES):
        text = path.read_text(encoding="utf-8")
        hosts = {m.group(0) for m in ABSOLUTE_URL.finditer(text)} - NAMESPACES
        assert not hosts, f"{_url_of(path)} names outside addresses: {sorted(hosts)}"


def test_the_whole_static_payload_fits_the_budget():
    total = sum(p.stat().st_size for p in _files())
    assert total < BUDGET_BYTES, f"static files weigh {total:,} bytes; the budget is {BUDGET_BYTES:,}"


def test_every_panel_is_a_labelled_landmark_with_a_heading():
    page = _page()
    ids = {attrs["id"]: tag for tag, attrs in page.tags if "id" in attrs}
    tags = [tag for tag, _ in page.tags]
    assert tags.count("main") == 1 and "footer" in tags and tags.count("h1") == 1
    masthead = next(attrs for tag, attrs in page.tags if attrs.get("id") == "desk-status")
    assert masthead and ids["desk-status"] == "header"
    panels = [
        attrs for tag, attrs in page.tags if tag == "section" and "panel" in attrs.get("class", "").split()
    ]
    expected = {"funnel", "bots", "tape", "signals", "briefs", "kills", "lag", "paper", "whales", "rubric"}
    assert {p.get("id") for p in panels} == expected
    for panel in panels:
        label = panel.get("aria-labelledby", "")
        assert label, f"section #{panel['id']} has no aria-labelledby"
        assert ids.get(label) == "h2", (
            f"section #{panel['id']} is labelled by <{ids.get(label)}>, not a heading"
        )
    dialog = next(attrs for tag, attrs in page.tags if tag == "dialog")
    assert ids.get(dialog.get("aria-labelledby", "")) == "h2"


def test_tables_name_their_header_cells_and_only_the_announcer_is_live():
    page = _page()
    for tag, attrs in page.tags:
        if tag == "th":
            assert attrs.get("scope") in {"col", "row"}, f"<th> without a scope: {attrs}"
    live = [attrs.get("id") for tag, attrs in page.tags if "aria-live" in attrs]
    assert live == ["announcer"]


def test_every_panel_says_it_is_waiting_until_the_desk_answers():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for panel in PANELS:
        start = html.index(f'id="{panel}"')
        section = html[start : html.index("</section>", start)]
        note = f'<p class="pnote" id="{panel}-note">{WAITING}</p>'
        assert note in section, f"#{panel} has no waiting note of its own"


def test_filters_stay_disabled_until_their_panel_has_loaded():
    controls = [
        attrs
        for tag, attrs in _page().tags
        if attrs.get("id") in FILTERS or (tag == "input" and attrs.get("name") == "tape-verdict")
    ]
    assert len(controls) == len(FILTERS) + 4, "five filters and the four verdict buttons"
    live = [attrs.get("id") or attrs.get("value") or "all" for attrs in controls if "disabled" not in attrs]
    assert not live, f"filters live before anything loaded: {live}"


def test_the_funnel_starts_drawn_as_empty():
    stages = next(attrs for _, attrs in _page().tags if attrs.get("id") == "stages")
    assert "is-empty" in stages.get("class", "").split()


def test_skip_links_lead_past_the_masthead_and_the_tape():
    page = _page()
    ids = {attrs["id"] for _, attrs in page.tags if "id" in attrs}
    skips = [
        attrs.get("href", "") for tag, attrs in page.tags if tag == "a" and "skip" in attrs.get("class", "")
    ]
    assert skips == ["#funnel", "#tape", "#signals"]
    assert all(href[1:] in ids for href in skips)
    first = next(attrs for tag, attrs in page.tags if tag in {"a", "button", "input", "select"})
    assert first.get("class") == "skip", "the skip links are the first stops on the page"


def test_the_sample_banner_and_the_connection_notice_are_named_regions():
    by_id = {attrs["id"]: (tag, attrs) for tag, attrs in _page().tags if "id" in attrs}
    for key in ("sample-banner", "connbar"):
        tag, attrs = by_id[key]
        assert tag == "section" and attrs.get("aria-label"), f"#{key} is not a named region"
        assert "hidden" in attrs, f"#{key} shows before the desk has said anything"


def test_the_light_theme_is_the_same_whether_chosen_or_followed():
    colours = _theme_colours()
    assert colours["light"] == colours["system light"]


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_text_marks_and_labels_clear_wcag_contrast(theme):
    colours = _theme_colours()[theme]
    pairs = [(ink, surface, 4.5) for ink in TEXT_INKS for surface in ("panel", "panel-2")]
    pairs += [(mark, surface, 3.0) for mark in MARKS for surface in ("panel", "panel-2", "track")]
    pairs += [(ink, fill, 4.5) for ink, fill in LABELS]
    low = [
        f"--{fg} on --{bg}: {ratio:.2f} < {need}"
        for fg, bg, need in pairs
        for ratio in [_contrast(colours[fg], colours[bg])]
        if ratio < need
    ]
    assert not low, f"{theme}: {low}"
