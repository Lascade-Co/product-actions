"""Link checks for Trends sources: port of check-links.mjs verifyUrl."""
import json
from io import BytesIO
from datetime import datetime
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BROWSER_UA = "Mozilla/5.0 (compatible; MarineRadarBot/1.0; +https://www.marineradar.com)"
TIMEOUT = 20
MAX_REDIRECTS = 5
RETRIES = 1
TEXT_LIMIT = 20_000
BODY_LIMIT = 1_000_000  # Inline styles and scripts can precede the story by hundreds of KB.

_sleep = time.sleep

WRAPPER_HOSTS = ("vertexaisearch.cloud.google.com", "news.google.com")

SOFT_404 = [re.compile(p, re.I) for p in (
    r"\b(page|article|story|content) (you (are|were) looking for )?(could not|couldn'?t|cannot|can'?t) be found\b",
    r"\bpage not found\b",
    r"\b(this )?(page|article|story) (is )?no longer (available|exists|published)\b",
    r"\bthe (page|article) you requested (was not found|does not exist|has been removed)\b",
    r"\bsorry,? (we )?(can'?t|cannot|could not) find (that|this|the) page\b",
    r"\bwe can'?t seem to find the page\b",
)]
NO_RESULTS = [re.compile(p, re.I) for p in (
    r"\bsorry,? no results matched your query\b",
    r"\bno (search )?results (were )?found\b",
    r"\bno results for\b",
    r"\byour search (did not|didn'?t) match any\b",
    r"\bno (articles|stories|posts|items|matches|entries) (were )?found\b",
    r"\bnothing (was )?found (for|matching)\b",
    r"\bwe (could ?n'?t|couldn'?t|cannot|can'?t) find any (results|articles|matches)\b",
    r"\b0 results\b",
    r"\btry (again with )?(different|other) (keywords|search terms)\b",
)]
SEARCHY_SEGMENT = {
    "search", "searches", "search-results", "searchresults", "results", "find",
    "suche", "recherche", "busqueda", "busca", "pesquisa", "cerca", "sok",
}
SEARCHY_PARAM = re.compile(
    r"^(s|q|query|search|searchterm|keyword|keywords|term|terms|blob|text)$", re.I)
NON_OUTLET_HOST = re.compile(
    r"(^|\.)(facebook\.com|fb\.watch|x\.com|twitter\.com|t\.co|instagram\.com|threads\.net|"
    r"tiktok\.com|youtube\.com|youtu\.be|linkedin\.com|lnkd\.in|reddit\.com|redd\.it|t\.me|"
    r"telegram\.me|pinterest\.[a-z.]+|news\.google\.com|google\.[a-z.]+|bing\.com|"
    r"duckduckgo\.com|vertexaisearch\.cloud\.google\.com)$", re.I)
DNS_FAILURE = re.compile(
    r"ENOTFOUND|EAI_AGAIN|getaddrinfo|could not resolve host|name or service not known|"
    r"nodename nor servname|failed to resolve|name resolution", re.I)
ARTICLE_META = [
    re.compile(r"<meta[^>]+og:type[^>]+content=[\"']article[\"']", re.I),
    re.compile(r"<meta[^>]+content=[\"']article[\"'][^>]+og:type", re.I),
    re.compile(r"\"@type\"\s*:\s*\"?(NewsArticle|ReportageNewsArticle|Article|BlogPosting|LiveBlogPosting)\"?"),
]


@dataclass
class LinkResult:
    url: str
    final_url: str
    status: int | None
    ok: bool
    reason: str
    text: str = ""
    published: str | None = None
    blocked: bool = False  # not ok, but only because we were not allowed to look
    site_name: str = ""  # the outlet's own name (og:site_name / JSON-LD publisher), when the page gives one
    modified: str | None = None


_CHROME = re.compile(r"(?:^|[-_\s])(?:nav|navbar|navigation|menu|footer|breadcrumbs?|"
                     r"lang(?:uage)?s?$|lang(?:uage)?[-_](?:switcher|selector|list|dropdown)|"
                     r"byline|copyright|sidebar|social-share)(?:$|[-_\s])", re.I)
_HEADING = re.compile(r"(?:^|[-_\s])(?:headline|title)(?:$|[-_\s])", re.I)


def _text(node) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ")).strip()


def _page_text(html: str) -> tuple[str, str, str]:
    """Return broad text for error checks, readable text, and independent body evidence."""
    soup = BeautifulSoup(html[:BODY_LIMIT], "html.parser")
    for tag in soup(["script", "style", "svg", "noscript", "template"]):
        tag.decompose()
    broad = _text(soup)
    title = _text(soup.title) if soup.title else ""
    # Some sites wrap the entire article in a form. Remove controls, not the form.
    for tag in soup.select('head, title, nav, menu, footer, aside, button, select, textarea, '
                           '[hidden], [aria-hidden="true"], [role="navigation"], [role="menu"], '
                           '[role="contentinfo"], [role="banner"], [role="search"]'):
        tag.decompose()
    for tag in soup.find_all(class_=_CHROME) + soup.find_all(id=_CHROME):
        # Document classes like has-sidebar describe layout, not a sidebar itself.
        if tag.name not in ("html", "body"):
            tag.decompose()
    # The first article may be a teaser. Prefer an explicit story container.
    root = soup.select_one("main .entry-content") or soup.find(class_="entry-content")
    # A WordPress entry can contain nested recommendations and newsletter forms. Keep
    # direct paragraphs when present, but retain nested-only article layouts as a fallback.
    paragraphs = root.find_all('p', recursive=False) if root else soup.select('main .body > p')
    if any(_text(p) for p in paragraphs):
        root = soup.new_tag('div')
        for paragraph in paragraphs:
            root.append(paragraph.extract())
    elif root is None:
        root = soup.find('article') or soup.find('main') or soup.find(role='main') or soup
    readable = _text(root)
    # A heading or a directory of links can easily exceed the length threshold.
    # Keep inline links in the returned text but don't count them as prose.
    for tag in root.select('header, h1, h2, h3, h4, h5, h6, a, time, [role="heading"], [itemprop="headline"]'):
        tag.decompose()
    for tag in root.find_all(class_=_HEADING) + root.find_all(id=_HEADING):
        tag.decompose()
    body = _text(root)
    return broad, readable, "" if body.casefold() in title.casefold() else body


def readable_text(html: str, light: bool = False) -> str:
    broad, readable, _ = _page_text(html)
    return broad if light else readable


def _looks_like_article(html: str) -> bool:
    return any(p.search(html) for p in ARTICLE_META)


def _head_title(html: str) -> str:
    m = re.search(r"<title[^>]*>([^<]{0,300})</title>", html[:30_000], re.I)
    return m.group(1).strip() if m else ""


def _soft_not_found(html: str, text: str) -> str | None:
    title = _head_title(html)
    if re.match(r"\s*(404|error 404)\b", title, re.I) or re.search(r"\b(404|page not found)\b", title, re.I):
        if not _looks_like_article(html):
            return f'title says "{title[:60]}"'
    if any(p.search(text[:40_000]) for p in SOFT_404) and not _looks_like_article(html):
        return 'the page body is a "not found" page'
    return None


def _empty_search_page(html: str, text: str, searchy: bool) -> str | None:
    if not any(p.search(text[:40_000]) for p in NO_RESULTS):
        return None
    if not searchy and _looks_like_article(html):
        return None
    return "it is a site search page that found no results" if searchy else "the page reports no results found"


def looks_like_search_url(url: str) -> bool:
    u = urlparse(url)
    for seg in u.path.split("/"):
        if re.sub(r"\.\w+$", "", seg.lower()) in SEARCHY_SEGMENT:
            return True
    return any(SEARCHY_PARAM.match(k) for k in parse_qs(u.query, keep_blank_values=True))


def _segments(path: str) -> list[str]:
    return [s for s in (path or "/").split("/") if s]


def is_shallow_path(path: str) -> bool:
    segs = _segments(path)
    if not segs:
        return True
    return len(segs) == 1 and len(segs[0]) <= 12


def _is_wrapper(host: str) -> bool:
    return host in WRAPPER_HOSTS


def _published(html: str, field="datePublished") -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    prop = "article:modified_time" if field == "dateModified" else "article:published_time"
    for attrs in ({"property": prop}, {"name": prop}, {"itemprop": field}):
        tag = soup.find("meta", attrs=attrs)
        d = _day(tag.get("content") if tag else None)
        if d:
            return d
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except ValueError:
            continue
        d = _find_date_published(data, field)
        if d:
            return d
    return None


SITE_NAME_MAX = 60


def _clean_name(v) -> str:
    name = re.sub(r"\s+", " ", v).strip() if isinstance(v, str) else ""
    if not name or len(name) > SITE_NAME_MAX or re.search(r"https?://|www\.|[<>{}|]", name, re.I):
        return ""
    return name


def site_name(html: str) -> str:
    """The outlet's name as the page states it (og:site_name, application-name, JSON-LD publisher), or ""."""
    soup = BeautifulSoup(html[:BODY_LIMIT], "html.parser")
    for attrs in ({"property": "og:site_name"}, {"name": "og:site_name"}, {"name": "application-name"}):
        tag = soup.find("meta", attrs=attrs)
        name = _clean_name(tag.get("content") if tag else None)
        if name:
            return name
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except ValueError:
            continue
        for node in data if isinstance(data, list) else [data]:
            pub = node.get("publisher") if isinstance(node, dict) else None
            pub = pub[0] if isinstance(pub, list) and pub else pub
            name = _clean_name(pub.get("name") if isinstance(pub, dict) else None)
            if name:
                return name
    return ""


def _find_date_published(node, field="datePublished") -> str | None:
    if isinstance(node, dict):
        d = _day(node.get(field))
        if d:
            return d
        node = list(node.values())
    if isinstance(node, list):
        for v in node:
            if isinstance(v, (dict, list)):
                d = _find_date_published(v, field)
                if d:
                    return d
    return None


def _day(v) -> str | None:
    # Retain full timestamps, while allowing date-only metadata as date-only.
    if isinstance(v, str):
        value = v.strip()
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return value
        except ValueError:
            pass
    return None


def pdf_text(content: bytes) -> str:
    from pypdf import PdfReader
    if len(content) > 10_000_000:
        raise ValueError("PDF exceeds 10 MB")
    reader = PdfReader(BytesIO(content))
    chunks = []
    for page in reader.pages[:20]:
        chunks.append(page.extract_text() or "")
        if sum(map(len, chunks)) >= TEXT_LIMIT:
            break
    return re.sub(r"\s+", " ", " ".join(chunks)).strip()[:TEXT_LIMIT]


def _hop(session, url: str):
    """One HTTP hop. Never raises: returns (response|None, error text)."""
    try:
        resp = session.get(
            url,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        return resp, ""
    except requests.RequestException as e:
        return None, f"{type(e).__name__}: {e}"


def _transient(resp, err: str) -> bool:
    if resp is None:
        return not DNS_FAILURE.search(err)
    return resp.status_code in (408, 425, 429) or resp.status_code >= 500


def resolve_redirects(session, url: str) -> str:
    """Follow redirects manually (wrappers only need this); returns the last URL reached."""
    current = url
    for _ in range(MAX_REDIRECTS):
        resp, _err = _hop(session, current)
        if resp is None or not 300 <= resp.status_code < 400:
            return current
        loc = resp.headers.get("location") or resp.headers.get("Location")
        if not loc:
            return current
        current = urljoin(current, loc)
    return current


def check_url(session, url: str, *, source: bool) -> LinkResult:
    url = (url or "").strip()

    def res(ok, reason, final=None, status=None, text="", published=None, blocked=False, site_name="", modified=None):
        return LinkResult(url, final or url, status, ok, reason, text, published, blocked, site_name, modified)

    def dead(reason, final=None, status=None):
        return res(False, reason, final, status)

    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return dead("not a URL")
    if parsed.scheme not in ("http", "https") or not host:
        return dead("not a URL" if not host else f"unsupported scheme {parsed.scheme}:")
    if "." not in host:
        return dead("hostname is not a domain")
    wrapper = _is_wrapper(host)
    if source and NON_OUTLET_HOST.search(host) and not wrapper:
        return dead(f"{host} is a social/aggregator host, not an outlet; cite the outlet that reported it")
    if source and not wrapper and is_shallow_path(parsed.path) and not parsed.query:
        return dead("not an article URL (bare domain or section index); cite the story, not the front page")
    if not wrapper and looks_like_search_url(url):
        return dead("a site search / query-results page, not an article; cite the story itself")

    start_depth = len(_segments(parsed.path))
    current = url
    for i in range(MAX_REDIRECTS + 1):
        resp, err = _hop(session, current)
        for _ in range(RETRIES):
            if not _transient(resp, err):
                break
            _sleep(0.6)
            resp, err = _hop(session, current)

        if resp is None:
            if DNS_FAILURE.search(err):
                return dead(f"host does not resolve ({err[:120]})", current)
            return res(False, f"unreachable ({err[:120]})", current, blocked=True)

        status = resp.status_code
        if 300 <= status < 400:
            loc = resp.headers.get("location") or resp.headers.get("Location")
            if not loc:
                return res(False, f"HTTP {status} with no Location header", current, status, blocked=True)
            try:
                nxt = urljoin(current, loc)
                nxt_path = urlparse(nxt).path
                urlparse(nxt).hostname  # noqa: B018  (validates)
            except ValueError:
                return dead(f"HTTP {status} to an unparseable Location", current, status)
            from_wrapper = _is_wrapper((urlparse(current).hostname or "").lower())
            if not from_wrapper and start_depth >= 2 and is_shallow_path(nxt_path):
                return dead(f"redirects to {nxt_path or '/'} (article gone / never existed)", nxt, status)
            if not from_wrapper and start_depth >= 2 and looks_like_search_url(nxt):
                return dead("redirects to a site search page (article gone / never existed)", nxt, status)
            current = nxt
            continue

        final_host = (urlparse(current).hostname or "").lower()
        if status in (404, 410, 451, 400):
            return dead(f"HTTP {status}", current, status)
        if 200 <= status < 300:
            if source and NON_OUTLET_HOST.search(final_host):
                return dead(f"{final_host} is a social/aggregator host, not an outlet; cite the outlet that reported it",
                            current, status)
            if source and is_shallow_path(urlparse(current).path) and not urlparse(current).query:
                return dead("not an article URL (bare domain or section index); cite the story, not the front page",
                            current, status)
            content_type = resp.headers.get("Content-Type", resp.headers.get("content-type", "")).lower()
            content = getattr(resp, "content", b"")
            if "application/pdf" in content_type or content.startswith(b"%PDF-"):
                try:
                    text = pdf_text(content)
                except Exception:
                    return res(False, "PDF could not be extracted", current, status, blocked=True)
                if len(text) < 100:
                    return res(False, "PDF has no readable alert text", current, status, blocked=True)
                return res(True, f"HTTP {status} PDF", current, status, text)
            html = (resp.text or "")[:BODY_LIMIT]
            check_text, text, body = _page_text(html)
            soft = _soft_not_found(html, check_text)
            if soft:
                return dead(f"HTTP {status} but {soft}", current, status)
            empty = _empty_search_page(html, check_text, looks_like_search_url(current))
            if empty:
                return dead(f"HTTP {status} but {empty}", current, status)
            # A short official notice can be useful without 200 characters of page furniture.
            if source and len(body) < 60:
                return res(False, f"HTTP {status} with no readable article or alert body", current, status,
                           blocked=True)
            if not source and len(check_text) < 200:
                return res(False, f"HTTP {status} with a near-empty body (bot wall?)", current, status,
                           blocked=True)
            if not source and len(text) < 200:
                text = check_text
            return res(True, f"HTTP {status}", current, status, text[:TEXT_LIMIT], _published(html),
                       site_name=site_name(html), modified=_published(html, "dateModified"))
        return res(False, f"HTTP {status} (blocked to automated fetch, not confirmed dead)", current, status,
                   blocked=True)
    return dead(f"more than {MAX_REDIRECTS} redirects", current)
