"""Signed client for the marineradar.com Trends API."""
import json
import time
from urllib.parse import quote, quote_plus

import requests
from bs4 import BeautifulSoup

from tr_sign import site_signature

SIGNATURE_HEADER = "x-mr-signature"
TIMEOUT = 30


class SiteError(Exception):
    """The site refused or failed a request."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SiteUnavailable(SiteError):
    """The site answered 5xx."""


def _form_value(v: str) -> str:
    """Encode like JS URLSearchParams: only alphanumerics and *-._ stay; space is '+'."""
    return quote_plus(v, safe="*").replace("~", "%7E")


def form_encode(params: list[tuple[str, str]]) -> str:
    """Query string exactly as the Worker re-serialises it (URLSearchParams.toString()).

    The signature covers this string, so it must match byte for byte.
    """
    return "&".join(f"{_form_value(k)}={_form_value(v)}" for k, v in params)


class SiteClient:
    def __init__(self, session, origin: str, secret: str, clock=time.time):
        self.session = session
        self.origin = origin.rstrip("/")
        self.secret = secret
        self.clock = clock

    def _send(self, method: str, path_and_query: str, body: bytes = b"", content_type: str | None = None):
        headers = {SIGNATURE_HEADER: site_signature(method, path_and_query, body, self.secret, int(self.clock()))}
        kw = {"headers": headers, "timeout": TIMEOUT}
        if body:
            headers["content-type"] = content_type or "application/octet-stream"
            kw["data"] = body
        return self._request(method, self.origin + path_and_query, **kw)

    def _request(self, method: str, url: str, **kw):
        try:
            return self.session.request(method, url, **kw)
        except requests.RequestException as e:
            raise SiteUnavailable(f"{method} {url.split('?', 1)[0]}: {type(e).__name__}") from e

    @staticmethod
    def _json(resp, key: str, what: str):
        try:
            return resp.json()[key]
        except (ValueError, KeyError, TypeError) as e:
            raise SiteError(f"{what}: malformed response (no {key})", resp.status_code) from e

    @staticmethod
    def _check(resp, what: str) -> None:
        if resp.status_code >= 500:
            raise SiteUnavailable(f"{what}: site returned {resp.status_code}", resp.status_code)

    def index(self, since_iso: str, subjects: list[tuple[str, str]] | None = None) -> list[dict]:
        """Stories since `since_iso`, optionally only those sharing a subject.

        Subject values containing ',' are dropped (the server splits on commas). An empty
        or missing `subjects` list, or one left empty after dropping, means no subjects
        filter (the whole recent index).
        """
        params = [("since", since_iso)]
        kept = [f"{k}:{v}" for k, v in (subjects or []) if "," not in v and "," not in k]
        if kept:
            params.append(("subjects", ",".join(kept)))
        resp = self._send("GET", "/api/trends/stories?" + form_encode(params))
        self._check(resp, "story index")
        if resp.status_code != 200:
            raise SiteError(f"story index: site returned {resp.status_code}", resp.status_code)
        return self._json(resp, "stories", "story index")

    def publish(self, story: dict, dry: bool) -> tuple[int, dict]:
        """POST a story; returns (status, JSON) for 2xx and 4xx; raises SiteUnavailable on 5xx."""
        path = "/api/trends/stories" + ("?dry=1" if dry else "")
        body = json.dumps(story, ensure_ascii=False).encode("utf-8")
        resp = self._send("POST", path, body, "application/json")
        self._check(resp, "publish")
        try:
            data = resp.json()
        except ValueError:
            data = {}
        return resp.status_code, data

    def upload_media(self, slug: str, name: str, data: bytes, content_type: str) -> str:
        path = "/api/trends/media?" + form_encode([("slug", slug), ("name", name)])
        resp = self._send("POST", path, data, content_type)
        self._check(resp, "media upload")
        if resp.status_code != 201:
            raise SiteError(f"media upload: site returned {resp.status_code}", resp.status_code)
        return self._json(resp, "url", "media upload")

    def patch(self, slug: str, changes: dict, dry: bool = False) -> dict:
        path = "/api/trends/stories/" + quote(slug, safe="") + ("?dry=1" if dry else "")
        body = json.dumps(changes, ensure_ascii=False).encode("utf-8")
        resp = self._send("PATCH", path, body, "application/json")
        self._check(resp, "story patch")
        if resp.status_code != 200:
            raise SiteError(f"story patch: site returned {resp.status_code}", resp.status_code)
        try:
            return resp.json()
        except ValueError as e:
            raise SiteError("story patch: malformed response", resp.status_code) from e

    def story_text(self, slug: str) -> str:
        """Visible text of the public story page; empty when the page does not exist."""
        resp = self._request("GET", f"{self.origin}/trends/{quote(slug, safe='')}", timeout=TIMEOUT)
        if resp.status_code == 404:
            return ""
        self._check(resp, "story page")
        if resp.status_code != 200:
            raise SiteError(f"story page: site returned {resp.status_code}", resp.status_code)
        soup = BeautifulSoup(resp.text, "html.parser")
        body = soup.select_one('article .td-content')
        heading = soup.select_one('article h1') if body else None
        title = heading.get_text(' ', strip=True) if heading else ''
        for tag in soup(['script', 'style', 'nav', 'header', 'footer', 'aside']):
            tag.decompose()
        content = body or soup.find('article') or soup.find('main') or soup
        text = ' '.join(content.get_text(' ').split())
        if not text:
            return ''
        return f'{title} {text}'.strip()

    def corrections(self) -> list[dict] | None:
        """Story corrections/takedowns in the public log; None means not measured.

        Select explicit correction records, never arbitrary links. Chart and sitewide
        fixes are outside the wrong-story measure. Missing/changed markup is unknown,
        rather than a misleading zero. This page is public and receives no signature.
        """
        from datetime import date
        from urllib.parse import urljoin, urlparse
        try:
            response = self._request("GET", f"{self.origin}/trends/corrections", timeout=TIMEOUT)
        except SiteUnavailable:
            return None
        if response.status_code != 200:
            return None
        soup = BeautifulSoup(response.text, "html.parser")
        heading = soup.find("h1")
        if not heading or heading.get_text(" ", strip=True).lower() != "corrections log":
            return None
        if soup.select_one("article.cor .cor-empty"):
            return []
        listing = soup.select_one("article.cor ol.cor-list")
        if listing is None:
            return None
        result = []
        for item in listing.select("li.cor-item"):
            time_tag = item.select_one("time[datetime]")
            title = item.select_one(".cor-title")
            body = item.select_one(".cor-text")
            scope_tag = item.select_one(".cor-chip-story, .cor-chip-takedown, .cor-chip-chart, .cor-chip-sitewide")
            if time_tag is None or title is None or body is None or scope_tag is None:
                return None
            try:
                corrected_date = date.fromisoformat(time_tag["datetime"]).isoformat()
            except ValueError:
                return None
            scope = next(name.removeprefix("cor-chip-") for name in scope_tag.get("class", [])
                         if name in {"cor-chip-story", "cor-chip-takedown", "cor-chip-chart", "cor-chip-sitewide"})
            if scope not in ("story", "takedown"):
                continue
            link = item.select_one(".cor-link a[href]")
            slug = None
            if link:
                parsed = urlparse(urljoin(self.origin, link["href"]))
                parts = parsed.path.strip("/").split("/")
                if parsed.netloc == urlparse(self.origin).netloc and len(parts) == 2 and parts[0] == "trends":
                    slug = parts[1]
            result.append({"date": corrected_date, "title": title.get_text(" ", strip=True),
                           "body": body.get_text(" ", strip=True), "scope": scope,
                           "type": "takedown" if scope == "takedown" else "correction", "slug": slug})
        return result
