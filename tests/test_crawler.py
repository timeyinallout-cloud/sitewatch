import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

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
