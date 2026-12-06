import hashlib
import hmac
import json

import pytest

import tr_site
from tr_sign import site_signature

SECRET = "test-secret"
ORIGIN = "https://www.marineradar.com"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text
        self.content = text.encode()

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.response


def expected(t, method, path, body):
    mac = hmac.new(SECRET.encode(), f"{t}.{method}.{path}.".encode() + body, hashlib.sha256)
    return f"t={t},v1={mac.hexdigest()}"


def client(response, now=1_700_000_000):
    session = FakeSession(response)
    return tr_site.SiteClient(session, ORIGIN, SECRET, clock=lambda: now), session


def test_signature_matches_a_vector_computed_with_hmac():
    sig = site_signature("get", "/api/trends/stories?since=x", b"", SECRET, 1_700_000_000)
    assert sig == expected(1_700_000_000, "GET", "/api/trends/stories?since=x", b"")


def test_signed_string_includes_method_path_query_and_body():
    base = site_signature("POST", "/p?a=1", b"body", SECRET, 5)
    assert site_signature("GET", "/p?a=1", b"body", SECRET, 5) != base
    assert site_signature("POST", "/p?a=2", b"body", SECRET, 5) != base
    assert site_signature("POST", "/p?a=1", b"bodz", SECRET, 5) != base
    assert site_signature("POST", "/p?a=1", b"body", SECRET, 6) != base
    assert site_signature("POST", "/p?a=1", b"body", SECRET, 5) == base


def test_index_sends_subjects_as_kind_value_list_and_signs_empty_body():
    c, s = client(FakeResponse(200, {"stories": [{"slug": "a"}]}))
    out = c.index("2026-12-04T00:00:00Z", [("mmsi", "123456789"), ("place", "Suez Canal")])
    assert out == [{"slug": "a"}]
    method, url, kw = s.calls[0]
    path = "/api/trends/stories?since=2026-12-04T00%3A00%3A00Z&subjects=mmsi%3A123456789%2Cplace%3ASuez+Canal"
    assert method == "GET" and url == ORIGIN + path
    assert kw["headers"]["x-mr-signature"] == expected(1_700_000_000, "GET", path, b"")
    assert not kw.get("data")


def test_index_without_subjects_and_colon_since_is_percent_encoded():
    c, s = client(FakeResponse(200, {"stories": []}))
    c.index("2026-12-04T10:20:30+00:00")
    _, url, kw = s.calls[0]
    path = "/api/trends/stories?since=2026-12-04T10%3A20%3A30%2B00%3A00"
    assert url == ORIGIN + path
    assert ":" not in url.split("?", 1)[1]
    assert kw["headers"]["x-mr-signature"] == expected(1_700_000_000, "GET", path, b"")


def test_publish_dry_adds_dry_param_and_signs_that_exact_path():
    c, s = client(FakeResponse(200, {"ok": True, "would": "created"}))
    story = {"slug": "a", "title": "Ünï"}
    status, data = c.publish(story, dry=True)
    assert (status, data) == (200, {"ok": True, "would": "created"})
    method, url, kw = s.calls[0]
    assert method == "POST" and url == ORIGIN + "/api/trends/stories?dry=1"
    body = kw["data"]
    assert json.loads(body) == story
    assert kw["headers"]["content-type"] == "application/json"
    assert kw["headers"]["x-mr-signature"] == expected(1_700_000_000, "POST", "/api/trends/stories?dry=1", body)


def test_publish_live_has_no_query_and_returns_409_json():
    c, s = client(FakeResponse(409, {"reason": "duplicate-slug"}))
    status, data = c.publish({"slug": "a"}, dry=False)
    assert (status, data) == (409, {"reason": "duplicate-slug"})
    assert s.calls[0][1] == ORIGIN + "/api/trends/stories"
    body = s.calls[0][2]["data"]
    assert s.calls[0][2]["headers"]["x-mr-signature"] == expected(1_700_000_000, "POST", "/api/trends/stories", body)


def test_upload_signs_the_raw_image_bytes():
    c, s = client(FakeResponse(201, {"url": "https://cdn.marineradar.com/marineradar/trends/a/cover.webp"}))
    data = b"RIFF\x00\x01binary\xff"
    url = c.upload_media("a", "cover.webp", data, "image/webp")
    assert url == "https://cdn.marineradar.com/marineradar/trends/a/cover.webp"
    method, called, kw = s.calls[0]
    path = "/api/trends/media?slug=a&name=cover.webp"
    assert method == "POST" and called == ORIGIN + path
    assert kw["data"] == data
    assert kw["headers"]["content-type"] == "image/webp"
    assert kw["headers"]["x-mr-signature"] == expected(1_700_000_000, "POST", path, data)


def test_upload_failure_raises():
    c, _ = client(FakeResponse(413, {"error": "body too large"}))
    with pytest.raises(tr_site.SiteError):
        c.upload_media("a", "cover.webp", b"x", "image/webp")


def test_5xx_from_index_raises_site_unavailable():
    c, _ = client(FakeResponse(503, {"error": "not configured"}))
    with pytest.raises(tr_site.SiteUnavailable):
        c.index("2026-12-04T00:00:00Z")


def test_index_401_raises_site_error():
    c, _ = client(FakeResponse(401, {"error": "unauthorized"}))
    with pytest.raises(tr_site.SiteError):
        c.index("2026-12-04T00:00:00Z")


def test_story_text_strips_chrome_and_404_is_empty():
    html = ("<html><head><style>x{}</style></head><body><nav>Menu</nav><header>Top</header>"
            "<script>var a=1</script><main><h1>Title</h1><p>Body text.</p></main><footer>Foot</footer></body></html>")
    c, s = client(FakeResponse(200, text=html))
    text = c.story_text("a-story")
    assert s.calls[0][0] == "GET" and s.calls[0][1] == ORIGIN + "/trends/a-story"
    assert "Title" in text and "Body text." in text
    for junk in ("Menu", "Top", "var a", "Foot", "x{}"):
        assert junk not in text
    c404, _ = client(FakeResponse(404, text="nope"))
    assert c404.story_text("missing") == ""


def test_form_encode_matches_urlsearchparams():
    assert tr_site.form_encode([("a", "x y"), ("b", "~*-._:,/")]) == "a=x+y&b=%7E*-._%3A%2C%2F"


def test_index_drops_comma_subjects_and_empty_means_no_filter():
    c, s = client(FakeResponse(200, {"stories": []}))
    c.index("2026-12-04T00:00:00Z", [("place", "Rotterdam, NL"), ("keyword", "iran")])
    assert s.calls[0][1].endswith("subjects=keyword%3Airan")
    c.index("2026-12-04T00:00:00Z", [("place", "a,b")])
    c.index("2026-12-04T00:00:00Z", [])
    assert all("subjects" not in call[1] for call in s.calls[1:])


def test_network_errors_become_site_unavailable():
    import requests

    class Boom:
        def request(self, *a, **k):
            raise requests.ConnectionError("down")

    c = tr_site.SiteClient(Boom(), ORIGIN, SECRET, clock=lambda: 1)
    for call in (lambda: c.index("x"), lambda: c.publish({}, True), lambda: c.upload_media("a", "b", b"x", "image/webp"), lambda: c.story_text("a")):
        with pytest.raises(tr_site.SiteUnavailable):
            call()


def test_malformed_success_bodies_raise_site_error():
    class NotJson(FakeResponse):
        def json(self):
            raise ValueError("no json")

    for resp in (FakeResponse(200, {"nope": 1}), NotJson(200)):
        c, _ = client(resp)
        with pytest.raises(tr_site.SiteError):
            c.index("2026-12-04T00:00:00Z")
    for resp in (FakeResponse(201, {}), NotJson(201)):
        c, _ = client(resp)
        with pytest.raises(tr_site.SiteError):
            c.upload_media("a", "cover.webp", b"x", "image/webp")


def test_patch_signs_exact_body_and_dry_query():
    c, s = client(FakeResponse(200, {"slug": "a", "status": "confirmed"}))
    assert c.patch("a", {"status": "confirmed"}, dry=True)["status"] == "confirmed"
    method, url, kw = s.calls[0]
    assert method == "PATCH" and url.endswith("/api/trends/stories/a?dry=1")
    assert kw["headers"]["x-mr-signature"] == expected(1_700_000_000, method, "/api/trends/stories/a?dry=1", kw["data"])


def test_patch_rejection_is_not_success():
    c, _ = client(FakeResponse(409, {"reason": "invalid-status-transition"}))
    with pytest.raises(tr_site.SiteError):
        c.patch("a", {"status": "developing"})


def test_corrections_reads_scoped_records_not_navigation_or_related_links():
    html = '''<nav><a href="/trends/menu-story">News</a></nav><h1>Corrections log</h1>
    <article class="cor"><ol class="cor-list">
      <li class="cor-item"><time datetime="2026-12-04">4 December 2026</time><span class="cor-chip-story">Story</span><h2 class="cor-title">Casualty figure corrected</h2><p class="cor-text">The source revised 10 deaths to 2.</p><p class="cor-link"><a href="/trends/ship-incident">Affected story</a></p></li>
      <li class="cor-item"><time datetime="2026-07-30">30 July 2026</time><span class="cor-chip-chart">Chart</span><h2 class="cor-title">Chart removed</h2><p class="cor-text">A normalization artifact.</p></li>
      <li class="cor-item"><time datetime="2026-12-05">5 December 2026</time><span class="cor-chip-takedown">Takedown</span><h2 class="cor-title">Unverified story withdrawn</h2><p class="cor-text">The report was false.</p></li>
    </ol><aside><a href="/trends/related-story">Related</a></aside></article>'''
    c, session = client(FakeResponse(200, text=html))
    records = c.corrections()
    assert len(records) == 2
    assert records[0] == {'date':'2026-12-04','title':'Casualty figure corrected','body':'The source revised 10 deaths to 2.','scope':'story','type':'correction','slug':'ship-incident'}
    assert records[1]['type'] == 'takedown'
    assert session.calls[0][1] == ORIGIN + '/trends/corrections'
    assert 'headers' not in session.calls[0][2]  # public page does not receive a signing credential


def test_corrections_distinguishes_known_empty_from_unavailable_or_changed_markup():
    empty = '<h1>Corrections log</h1><article class="cor"><div class="cor-empty">No corrections have been logged yet.</div></article>'
    c, _ = client(FakeResponse(200, text=empty))
    assert c.corrections() == []
    chart = '<h1>Corrections log</h1><article class="cor"><ol class="cor-list"><li class="cor-item"><time datetime="2026-07-30"></time><span class="cor-chip-sitewide">Site-wide</span><h2 class="cor-title">Attribution</h2><p class="cor-text">Site description fixed.</p></li></ol></article>'
    c, _ = client(FakeResponse(200, text=chart))
    assert c.corrections() == []
    for response in (FakeResponse(404), FakeResponse(503), FakeResponse(200, text='<h1>News</h1><a href="/trends/a">a</a>'), FakeResponse(200, text='<h1>Corrections log</h1><ol class="cor-list"><li class="cor-item">Broken record</li></ol>')):
        c, _ = client(response)
        assert c.corrections() is None


def test_corrections_network_failure_is_not_reported_as_zero():
    import requests
    class Offline:
        def request(self, *args, **kwargs):
            raise requests.Timeout('unavailable')
    assert tr_site.SiteClient(Offline(), ORIGIN, SECRET).corrections() is None
