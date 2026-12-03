"""Signed client for the marineradar.com Trends API."""
import json
import time
from urllib.parse import quote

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


def _query(params: list[tuple[str, str]]) -> str:
    return "&".join(f"{k}={quote(v, safe='')}" for k, v in params)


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
        return self.session.request(method, self.origin + path_and_query, **kw)

    @staticmethod
    def _check(resp, what: str) -> None:
        if resp.status_code >= 500:
            raise SiteUnavailable(f"{what}: site returned {resp.status_code}", resp.status_code)

    def index(self, since_iso: str, subjects: list[tuple[str, str]] | None = None) -> list[dict]:
        params = [("since", since_iso)]
        if subjects:
            params.append(("subjects", ",".join(f"{k}:{v}" for k, v in subjects)))
        resp = self._send("GET", "/api/trends/stories?" + _query(params))
        self._check(resp, "story index")
        if resp.status_code != 200:
            raise SiteError(f"story index: site returned {resp.status_code}", resp.status_code)
        return resp.json()["stories"]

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
        path = "/api/trends/media?" + _query([("slug", slug), ("name", name)])
        resp = self._send("POST", path, data, content_type)
        self._check(resp, "media upload")
        if resp.status_code != 201:
            raise SiteError(f"media upload: site returned {resp.status_code}", resp.status_code)
        return resp.json()["url"]

    def story_text(self, slug: str) -> str:
        """Visible text of the public story page; empty when the page does not exist."""
        resp = self.session.request("GET", f"{self.origin}/trends/{quote(slug, safe='')}", timeout=TIMEOUT)
        if resp.status_code == 404:
            return ""
        self._check(resp, "story page")
        if resp.status_code != 200:
            raise SiteError(f"story page: site returned {resp.status_code}", resp.status_code)
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        return " ".join(soup.get_text(" ").split())
