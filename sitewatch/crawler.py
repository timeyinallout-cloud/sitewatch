from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from sitewatch.config import Site

# What counts as "could not fetch". httpx raises InvalidURL, and ValueError
# subclasses such as IDNAError for an unencodable hostname, outside
# httpx.HTTPError; requests reported those as RequestException. Without them one
# malformed link on a page would crash the whole crawl. Error labels are the
# httpx class names (e.g. "error: ConnectError" where requests said
# "error: ConnectionError").
_FETCH_ERRORS = (httpx.HTTPError, httpx.InvalidURL, ValueError)
MALFORMED = "error: malformed URL"


def _resolve(base: str, ref: str) -> str | None:
    """Absolute http(s) URL for a link on `base`, None for other schemes.
    Raises ValueError for a link that cannot be parsed (e.g. "http://[::1"),
    which used to crash the whole crawl."""
    target = urljoin(base, ref)
    return target if urlparse(target).scheme in ("http", "https") else None


USER_AGENT = "sitewatch/0.1 (+https://github.com/timeyinallout-cloud/sitewatch)"
REQUEST_TIMEOUT = 15
SLOW_PAGE_SECONDS = 2.0
# Non-HTML links we still status-check but never crawl into or screenshot.
_SKIP_EXTENSIONS = (
    ".pdf", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".css", ".js", ".json", ".xml", ".zip", ".woff", ".woff2", ".txt",
)
# <link> covers many non-fetchable hints (preconnect, dns-prefetch,
# canonical, alternate...) -- only these rels actually load a resource.
_FETCHABLE_LINK_RELS = {"stylesheet", "icon", "shortcut icon", "apple-touch-icon", "manifest", "preload"}


@dataclass
class LinkIssue:
    page_url: str
    target_url: str
    status: int | str  # int status code, or a string like "timeout" / "error: ..."
    kind: str  # "link" or "asset"


@dataclass
class PageResult:
    url: str
    status: int | str
    elapsed_seconds: float
    is_html: bool
    title: str = ""


@dataclass
class CrawlResult:
    site: Site
    pages: list[PageResult] = field(default_factory=list)
    issues: list[LinkIssue] = field(default_factory=list)
    # External links whose site refused an automated check (REFUSED). Neither
    # broken nor fine: we could not find out, and the report says so.
    unchecked: list[LinkIssue] = field(default_factory=list)

    @property
    def slow_pages(self) -> list[PageResult]:
        return [p for p in self.pages if isinstance(p.elapsed_seconds, float)
                and p.elapsed_seconds > SLOW_PAGE_SECONDS]

    @property
    def unreachable_pages(self) -> list[PageResult]:
        """Pages whose fetch raised rather than returning a status code.

        A string status means the request never completed -- DNS, TLS,
        connection refused, timeout. Distinct from a page that answered 500:
        that one we saw.
        """
        return [p for p in self.pages if isinstance(p.status, str)]

    @property
    def broken_links(self) -> list[LinkIssue]:
        return [i for i in self.issues if i.kind == "link"]

    @property
    def broken_assets(self) -> list[LinkIssue]:
        return [i for i in self.issues if i.kind == "asset"]


def _same_host(a: str, b: str) -> bool:
    ha, hb = urlparse(a).netloc.lower(), urlparse(b).netloc.lower()
    return ha.removeprefix("www.") == hb.removeprefix("www.")


def _is_crawlable_html_link(url: str) -> bool:
    path = urlparse(url).path.lower()
    return not path.endswith(_SKIP_EXTENSIONS)


def crawl(site: Site, max_pages: int = 60, max_depth: int = 4,
          _checked_asset_cache: set[str] | None = None) -> CrawlResult:
    """BFS same-host crawl from the site's homepage. Records every page's
    status/timing, and separately status-checks (but doesn't recurse into)
    every embedded asset and off-host link it finds -- that's how a broken
    CDN reference or a dead outbound link gets caught without needing a
    browser."""
    result = CrawlResult(site=site)
    # One client per crawl (connection reuse, like the old requests.Session).
    # Redirects are followed everywhere, as requests did.
    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as session:

        seen: set[str] = set()
        checked_assets = _checked_asset_cache if _checked_asset_cache is not None else set()
        queue: deque[tuple[str, int]] = deque([(site.base_url + "/", 0)])
        seen.add(site.base_url + "/")

        while queue and len(result.pages) < max_pages:
            url, depth = queue.popleft()
            start = time.monotonic()
            try:
                resp = session.get(url, timeout=REQUEST_TIMEOUT)
                elapsed = time.monotonic() - start
                status = resp.status_code
            except _FETCH_ERRORS as exc:
                elapsed = time.monotonic() - start
                status = f"error: {exc.__class__.__name__}"
                result.pages.append(PageResult(url=url, status=status,
                                                elapsed_seconds=elapsed, is_html=False))
                # A page that could not be fetched at all is the most broken a page
                # can be, but until 2026-12-08 this branch recorded no issue --
                # only pages that *answered* with >=400 did. So a site that was
                # unreachable produced zero findings and scored green: a crawl that
                # never starts has no links to find broken. privacyscan.co.uk
                # reported "broken: 0" for seven consecutive weekly runs while its
                # TLS handshake was failing outright.
                #
                # _check_asset and _check_external already got this right -- they
                # treat a string status as an issue. Only the page fetch did not.
                result.issues.append(LinkIssue(page_url=url, target_url=url,
                                                status=status, kind="link"))
                continue

            content_type = resp.headers.get("content-type", "")
            is_html = "text/html" in content_type
            title = ""
            if is_html:
                soup = BeautifulSoup(resp.content, "html.parser")
                if soup.title and soup.title.string:
                    title = soup.title.string.strip()
            result.pages.append(PageResult(url=url, status=status, elapsed_seconds=elapsed,
                                            is_html=is_html, title=title))

            if status >= 400:
                result.issues.append(LinkIssue(page_url=url, target_url=url, status=status, kind="link"))

            if not is_html or depth >= max_depth:
                continue

            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
                    continue
                try:
                    target = _resolve(url, href)
                except ValueError:
                    result.issues.append(LinkIssue(page_url=url, target_url=href,
                                                   status=MALFORMED, kind="link"))
                    continue
                if target is None:
                    continue
                if _same_host(target, site.base_url):
                    clean = target.split("#")[0]
                    if clean in seen:
                        continue
                    if _is_crawlable_html_link(clean):
                        seen.add(clean)
                        queue.append((clean, depth + 1))
                    else:
                        # Same-host but not a page we'll crawl/screenshot (a PDF,
                        # a direct asset link, etc.) -- still confirm it resolves.
                        seen.add(clean)
                        _check_external(session, url, clean, checked_assets, result)
                else:
                    _check_external(session, url, target, checked_assets, result)

            for tag in soup.find_all(["img", "script"]):
                src = tag.get("src")
                if not src:
                    continue
                try:
                    target = _resolve(url, src)
                except ValueError:
                    result.issues.append(LinkIssue(page_url=url, target_url=src,
                                                   status=MALFORMED, kind="asset"))
                    continue
                if target is None:
                    continue
                _check_asset(session, url, target, checked_assets, result)

            for tag in soup.find_all("link", href=True):
                rel = " ".join(tag.get("rel", [])).lower()
                if rel not in _FETCHABLE_LINK_RELS:
                    continue
                try:
                    target = _resolve(url, tag["href"])
                except ValueError:
                    result.issues.append(LinkIssue(page_url=url, target_url=tag["href"],
                                                   status=MALFORMED, kind="asset"))
                    continue
                if target is None:
                    continue
                _check_asset(session, url, target, checked_assets, result)

    return result


# Every request identifies itself honestly as sitewatch (USER_AGENT). Until
# 11 Dec 2026 external checks pretended to be Chrome, to dodge sites that
# block bots; that is impersonation, and it also backfired: a site that drops
# a "Chrome" which doesn't behave like Chrome made a working link look broken.
# Sites we don't control may refuse an identified checker outright. Those
# answers (REFUSED) are recorded as "couldn't check", never as broken, because
# they say nothing about whether the link works for a visitor. External
# checks still get a longer timeout and a GET retry on any failure.
EXTERNAL_TIMEOUT = 20
REFUSED = frozenset({401, 403, 429})


def _check_status(session, target: str, *, external: bool) -> int | str:
    timeout = EXTERNAL_TIMEOUT if external else REQUEST_TIMEOUT
    headers = None
    try:
        resp = session.head(target, timeout=timeout, headers=headers)
        if resp.status_code < 400 and resp.status_code != 405:
            return resp.status_code
    except _FETCH_ERRORS:
        pass
    # HEAD failed, was rejected (405), or came back 4xx/5xx -- confirm with a
    # real GET before trusting that verdict.
    try:
        # Streamed: only the status is needed, never the body.
        with session.stream("GET", target, timeout=timeout, headers=headers) as resp:
            return resp.status_code
    except _FETCH_ERRORS as exc:
        return f"error: {exc.__class__.__name__}"


def _check_asset(session, page_url: str, target: str, cache: set[str], result: CrawlResult) -> None:
    if target in cache:
        return
    cache.add(target)
    external = not _same_host(target, page_url)
    status = _check_status(session, target, external=external)
    _record(result, LinkIssue(page_url=page_url, target_url=target, status=status, kind="asset"),
            external=external)


def _check_external(session, page_url: str, target: str, cache: set[str], result: CrawlResult) -> None:
    if target in cache:
        return
    cache.add(target)
    status = _check_status(session, target, external=True)
    _record(result, LinkIssue(page_url=page_url, target_url=target, status=status, kind="link"),
            external=True)


def _record(result: CrawlResult, issue: LinkIssue, *, external: bool) -> None:
    if isinstance(issue.status, int) and issue.status < 400:
        return
    if external and issue.status in REFUSED:
        result.unchecked.append(issue)  # refused an automated check: unknown
    else:
        result.issues.append(issue)
