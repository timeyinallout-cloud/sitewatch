import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest

from sitewatch.config import Site
from sitewatch.crawler import crawl

PAGES = {
    "/": b"""<html><head><title>Home</title>
        <link rel="preconnect" href="https://fonts.googleapis.com">
        <link rel="stylesheet" href="/style.css">
        <img src="/logo.png">
        </head><body>
        <a href="/about">About</a>
        <a href="/missing">Missing</a>
        <a href="mailto:hi@example.com">mail</a>
        </body></html>""",
    "/about": b"<html><head><title>About</title></head><body>ok <a href='/'>home</a></body></html>",
    "/style.css": b"body{}",
    "/logo.png": b"\x89PNG",
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in PAGES:
            self.send_response(200)
            ctype = "text/html" if self.path in ("/", "/about") else "application/octet-stream"
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(PAGES[self.path])
        else:
            self.send_response(404)
            self.end_headers()

    def do_HEAD(self):
        if self.path in PAGES:
            self.send_response(200)
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def test_crawl_finds_all_pages(server):
    result = crawl(Site(name="Test", base_url=server), max_pages=10, max_depth=3)
    urls = {p.url for p in result.pages}
    assert f"{server}/" in urls
    assert f"{server}/about" in urls


def test_crawl_flags_broken_link(server):
    result = crawl(Site(name="Test", base_url=server), max_pages=10, max_depth=3)
    broken_targets = {i.target_url for i in result.broken_links}
    assert f"{server}/missing" in broken_targets


def test_crawl_ignores_preconnect_hints(server):
    result = crawl(Site(name="Test", base_url=server), max_pages=10, max_depth=3)
    assert not any("fonts.googleapis.com" in i.target_url for i in result.issues)


def test_crawl_checks_stylesheet_asset(server):
    result = crawl(Site(name="Test", base_url=server), max_pages=10, max_depth=3)
    # style.css and logo.png both resolve fine -- no asset issues expected
    assert result.broken_assets == []


def test_crawl_stays_under_max_pages(server):
    result = crawl(Site(name="Test", base_url=server), max_pages=1, max_depth=3)
    assert len(result.pages) == 1


# --- a site that cannot be reached at all -------------------------------
#
# The regression these guard: until 2026-12-08 a page whose fetch *raised*
# was recorded in result.pages but never in result.issues, so an unreachable
# site produced zero findings and was reported green. privacyscan.co.uk sat
# at "broken: 0" for seven consecutive weekly runs while its TLS handshake
# was failing outright. A crawl that never starts has no links to find
# broken, so "no findings" has to mean "looked and found nothing", never
# "never looked".


@pytest.fixture
def dead_server():
    """A port with nothing listening: connections are refused immediately."""
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_port
    httpd.server_close()
    return f"http://127.0.0.1:{port}"


def test_unreachable_site_is_reported_broken_not_clean(dead_server):
    result = crawl(Site(name="Dead", base_url=dead_server), max_pages=10, max_depth=3)
    assert result.broken_links, (
        "an unreachable site must produce a finding — scoring it clean is how "
        "a real outage went unnoticed for seven weekly runs"
    )


def test_unreachable_page_is_recorded_with_a_string_status(dead_server):
    result = crawl(Site(name="Dead", base_url=dead_server), max_pages=10, max_depth=3)
    assert result.pages, "the attempted page should still be recorded"
    assert result.unreachable_pages == result.pages
    assert all(isinstance(p.status, str) for p in result.unreachable_pages)


def test_unreachable_issue_points_at_the_page_itself(dead_server):
    result = crawl(Site(name="Dead", base_url=dead_server), max_pages=10, max_depth=3)
    issue = result.broken_links[0]
    assert issue.page_url == issue.target_url
    assert str(issue.status).startswith("error:")


def test_a_reachable_site_has_no_unreachable_pages(server):
    result = crawl(Site(name="Test", base_url=server), max_pages=10, max_depth=3)
    assert result.unreachable_pages == []


# --- malformed links and page encodings (httpx switch, 11 Dec 2026) ---

ODD_PAGES = {
    "/": (b'<html><head><meta charset="windows-1252"><title>\x80 prices</title></head><body>'
          b'<a href="http://[::1">broken ipv6</a>'
          b'<img src="https://xn--/x.png">'
          b'<a href="/ok">fine</a></body></html>'),
    "/ok": b"<html><head><title>OK</title></head><body>fine</body></html>",
}


class _OddHandler(_Handler):
    def do_GET(self):
        if self.path in ODD_PAGES:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")  # no charset: it is in the page
            self.end_headers()
            self.wfile.write(ODD_PAGES[self.path])
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture
def odd_server():
    httpd = HTTPServer(("127.0.0.1", 0), _OddHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def test_malformed_links_are_reported_not_fatal(odd_server):
    # "http://[::1" used to raise out of urlparse and end the whole crawl.
    result = crawl(Site(name="Odd", base_url=odd_server), max_pages=10, max_depth=3)
    assert {p.url.rsplit("/", 1)[-1] for p in result.pages} == {"", "ok"}
    by_target = {i.target_url: i for i in result.issues}
    assert by_target["http://[::1"].status == "error: malformed URL"
    assert by_target["https://xn--/x.png"].kind == "asset"
    assert str(by_target["https://xn--/x.png"].status).startswith("error:")


def test_title_uses_the_pages_own_charset(odd_server):
    result = crawl(Site(name="Odd", base_url=odd_server), max_pages=10, max_depth=3)
    home = next(p for p in result.pages if p.url.endswith(":" + odd_server.rsplit(":", 1)[1] + "/"))
    assert home.title == "€ prices"


# --- honest identity, and refusals are "couldn't check", not broken ---

SEEN_AGENTS: list[str] = []


class _ExternalHandler(BaseHTTPRequestHandler):
    CODES: ClassVar[dict[str, int]] = {"/refuses": 403, "/rate-limited": 429, "/gone": 404, "/fine": 200}

    def _answer(self):
        SEEN_AGENTS.append(self.headers.get("User-Agent", ""))
        self.send_response(self.CODES.get(self.path, 404))
        self.end_headers()

    do_GET = do_HEAD = _answer

    def log_message(self, *a):
        pass


def _serve(handler):
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}"


def test_refusals_are_unchecked_real_breaks_are_broken_and_ua_is_honest():
    from sitewatch.crawler import USER_AGENT
    ext, ext_url = _serve(_ExternalHandler)
    links = "".join(f'<a href="{ext_url}{p}">x</a>' for p in _ExternalHandler.CODES)
    page = f"<html><head><title>Links</title></head><body>{links}</body></html>".encode()

    class _Site(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *a):
            pass

    site, site_url = _serve(_Site)
    SEEN_AGENTS.clear()
    try:
        result = crawl(Site(name="Links", base_url=site_url), max_pages=5, max_depth=1)
    finally:
        ext.shutdown(); site.shutdown()
    assert sorted((i.target_url.rsplit("/", 1)[1], i.status) for i in result.unchecked) == \
        [("rate-limited", 429), ("refuses", 403)]
    assert [(i.target_url.rsplit("/", 1)[1], i.status) for i in result.issues] == [("gone", 404)]
    assert SEEN_AGENTS and set(SEEN_AGENTS) == {USER_AGENT}
