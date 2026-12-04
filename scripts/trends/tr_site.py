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

    def story_text(self, slug: str) -> str:
        """Visible text of the public story page; empty when the page does not exist."""
        resp = self._request("GET", f"{self.origin}/trends/{quote(slug, safe='')}", timeout=TIMEOUT)
        if resp.status_code == 404:
            return ""
        self._check(resp, "story page")
        if resp.status_code != 200:
            raise SiteError(f"story page: site returned {resp.status_code}", resp.status_code)
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        return " ".join(soup.get_text(" ").split())
