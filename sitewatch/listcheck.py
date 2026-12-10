"""Compare sites.toml with Foreman's public status page.

Two monitors watch the fleet: Foreman (hourly uptime, list kept in its
database and edited at /settings/sites) and sitewatch (weekly crawl, list in
sites.toml). Nothing kept the two lists in step, and on 10 Dec 2026 they had
drifted: ExposureGuard was in Foreman's list only, so it had never been
crawled. This reads the site URLs off Foreman's public /status page (no
credentials) and reports any difference either way.

Exit: 0 same list, 1 drift, 3 could not read Foreman's list (never "no drift").
"""
from __future__ import annotations

import html
import re
import urllib.request
from typing import Callable

from sitewatch.config import Site

DEFAULT_STATUS_URL = "https://tronk-foreman.fly.dev/status"
_SITE_NAME = re.compile(r'class="site-name"[^>]*>\s*([^<]+?)\s*<', re.S)


def _origin(url: str) -> str:
    return url.strip().rstrip("/").lower()


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "sitewatch check-list"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def foreman_sites(page: str) -> set[str]:
    return {_origin(html.unescape(m)) for m in _SITE_NAME.findall(page)
            if html.unescape(m).strip().startswith("http")}


def compare(sites: list[Site], status_url: str = DEFAULT_STATUS_URL,
            fetch: Callable[[str], str] = fetch_text) -> tuple[int, list[str]]:
    try:
        theirs = foreman_sites(fetch(status_url))
    except Exception as exc:  # noqa: BLE001
        return 3, [f"COULD NOT CHECK: {status_url}: {exc}"]
    if not theirs:
        return 3, [f"COULD NOT CHECK: no sites found on {status_url} (page layout changed?)"]
    ours = {_origin(s.base_url): s for s in sites}
    lines = []
    for url in sorted(theirs - set(ours)):
        lines.append(f"Only in Foreman: {url} (sitewatch never crawls it; add it to sites.toml)")
    for url in sorted(set(ours) - theirs):
        lines.append(f"Only in sitewatch: {url} (no hourly uptime check; add it at Foreman's /settings/sites)")
    paused_watched = [s for u, s in ours.items() if s.paused and u in theirs]
    for s in paused_watched:
        lines.append(f"Paused but on Foreman's public status page as a live service: {s.base_url} "
                     f"({s.paused})")
    drift = len(theirs ^ set(ours))
    return (1 if drift else 0), lines or [f"Same {len(theirs)} site(s) in both lists."]
