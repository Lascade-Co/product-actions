"""Trends orchestrator: every external call is faked (site, news, links, Claude, card, Telegram)."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

import trends_main
import tr_report
from tr_budget import ClaudeError
from tr_links import LinkResult
from tr_news import Lead
from tr_testkit import Resp

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FIXTURE = json.loads((HERE / "fixtures" / "tr_story_valid.json").read_text())
NOW = datetime(2026, 12, 4, 12, 20, tzinfo=timezone.utc)
ENV = {
    "TRENDS_PUBLISH_SECRET": "SENTINEL-site-secret-7f3a9c", "MARINERADAR_SITE_ORIGIN": "https://www.marineradar.com",
    "GEMINI_API_KEY": "SENTINEL-gemini-key-41b2",
    "SCRAPECREATORS_API_KEY": "SENTINEL-scrapecreators-key-5c7a",
    "TELEGRAM_BOT_TOKEN": "SENTINEL-bot-token-2e8f", "TELEGRAM_CHAT_ID": "-100",
}
WEBP = b"RIFF\x00\x00\x00\x00WEBPfake"
TEXT_A = ("Iranian forces seized the tanker Talara in the Strait of Hormuz on Wednesday. "
          "The crew of 21 is safe, officials said. ") * 4
TEXT_B = ("Panama Canal officials paused transits after a bulk carrier ran aground near Gatun. "
          "Traffic for 12 ships was held. ") * 4


def lead(url, outlet, title="Headline"):
    return Lead(url=url, title=title, outlet=outlet, date="2026-12-03", provider="gemini", topic="ship seized")


LEADS = [
    lead("https://gcaptain.com/news/tanker-seized", "gcaptain.com", "Tanker seized"),
    lead("https://www.reuters.com/world/tanker-talara-seized", "reuters.com", "Talara seized"),
    lead("https://maritime-executive.com/article/canal-grounding", "maritime-executive.com", "Canal grounding"),
    lead("https://splash247.com/bulker-aground-panama", "", "Bulker aground"),
]
TEXTS = {LEADS[0].url: TEXT_A, LEADS[1].url: TEXT_A, LEADS[2].url: TEXT_B, LEADS[3].url: TEXT_B}

DRAFT_A = {
    "title": "Tanker Talara seized in the Strait of Hormuz",
    "summary": "Iranian forces seized the tanker Talara in the Strait of Hormuz, gCaptain and Reuters report.",
    "paragraphs": ["gCaptain reports that Iranian forces seized the tanker Talara on Wednesday.",
                   "Reuters says the crew of 21 is safe."],
    "subjects": [{"kind": "place", "value": "Strait of Hormuz"}, {"kind": "keyword", "value": "Talara"}],
    "social": {"x": "Tanker Talara seized near Hormuz.", "instagram": "Talara seized.", "forum": "Talara seized."},
    "follow_up_of": None,
    "event_date": "2026-12-03",
}
DRAFT_B = {
    "title": "Bulk carrier aground near Gatun halts Panama Canal",
    "summary": "A bulk carrier ran aground near Gatun and Panama Canal transits paused.",
    "paragraphs": ["Maritime Executive reports a bulk carrier ran aground near Gatun.",
                   "Splash says traffic for 12 ships was held."],
    "subjects": [{"kind": "place", "value": "Gatun"}],
    "social": {"x": "Panama Canal transits paused.", "instagram": "Canal paused.", "forum": "Canal paused."},
    "follow_up_of": None,
    "event_date": "2026-12-03",
}


class FakeSite:
    """SiteClient session: routes by method and path; records every call."""

    def __init__(self, index=None, index_status=200, dry=None, live=None, media=None, related=None, pages=None):
        self.index_rows = index or []
        self.index_status = index_status
        self.dry = list(dry or [])
        self.live = list(live or [])
        self.media = media
        self.related = related or []
        self.pages = pages or {}
        self.calls = []
        self.desk = {}

    @staticmethod
    def _next(queue, default):
        if not queue:
            return default
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        path = url.split("://", 1)[1].split("/", 1)[1]
        from urllib.parse import parse_qs, urlsplit
        if path.startswith("api/trends/spend"):
            return Resp(200, {"spentMicros":0,"ok":True})
        if path.startswith("api/trends/desk"):
            query = parse_qs(urlsplit(url).query)
            if method == "PUT":
                body = json.loads(kw["data"])
                self.desk[(body["ns"],body["key"])] = {"value":body["value"],"expiresAt":body["expiresAt"]}
                return Resp(200)
            ns, key = query["ns"][0], query.get("key", [None])[0]
            if method == "DELETE":
                self.desk.pop((ns,key),None)
                return Resp(200)
            if key is not None:
                return Resp(200,self.desk[(ns,key)]) if (ns,key) in self.desk else Resp(404)
            return Resp(200,{"items":[{"key":k,**value} for (n,k),value in self.desk.items() if n==ns]})
        if method == "PATCH":
            return Resp(200, json.loads(kw["data"]))
        if method == "GET" and path.startswith("api/trends/stories?"):
            if self.index_status != 200:
                return Resp(self.index_status)
            if "subjects=" in path:
                return Resp(200, {"stories": self.related})
            return Resp(200, {"stories": self.index_rows})
        if method == "POST" and path.startswith("api/trends/stories?dry=1"):
            return self._next(self.dry, Resp(200, {"ok": True, "would": "created"}))
        if method == "POST" and path == "api/trends/stories":
            return self._next(self.live, Resp(201, {"slug": json.loads(kw["data"])["slug"], "publishedAt":"2026-12-04T12:21:00Z"}))
        if method == "POST" and path.startswith("api/trends/media?"):
            if self.media is not None:
                return self.media
            slug = path.split("slug=", 1)[1].split("&", 1)[0]
            return Resp(201, {"url": f"https://cdn.marineradar.com/marineradar/trends/{slug}/cover.webp"})
        if method == "GET" and path.startswith("trends/"):
            slug = path[len("trends/"):]
            if slug in self.pages:
                return Resp(200, text=f"<html><body><article>{self.pages[slug]}</article></body></html>")
            return Resp(404)
        raise AssertionError(f"unexpected {method} {url}")

    def posts(self, frag):
        return [c for c in self.calls if c[0] == "POST" and frag in c[1]]

    def bodies(self, frag):
        return [json.loads(c[2]["data"]) for c in self.posts(frag)]


def gen(events, drafts=(DRAFT_A, DRAFT_B), seen=None):
    """Claude stub: selection returns `events`; writing returns the draft whose source URL is in the prompt."""
    def generate(prompt):
        if seen is not None:
            seen.append(prompt)
        if prompt.startswith("You choose"):
            return {"stories": events}
        if "gcaptain.com" in prompt:
            return json.loads(json.dumps(drafts[0]))
        return json.loads(json.dumps(drafts[1]))
    return generate


EVENT_A = {"lead_ids": [1, 2], "event_date": "2026-12-03", "follow_up_of": None, "why": "seizure"}
EVENT_B = {"lead_ids": [3, 4], "event_date": "2026-12-03", "follow_up_of": None, "why": "grounding"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    from copy import deepcopy
    state = {"leads": LEADS, "failed": [], "sent": [], "cards": []}

    def fake_find_news(session, topics, now, keys):
        assert topics and keys == {"gemini": ENV["GEMINI_API_KEY"], "scrapecreators": ENV["SCRAPECREATORS_API_KEY"]}
        return deepcopy(state["leads"]), list(state["failed"])

    def fake_check_url(session, url, *, source):
        assert source is True
        final = state.get("finals", {}).get(url, url)
        return LinkResult(url, final, 200, True, "HTTP 200", TEXTS.get(url, TEXT_A), "2026-12-03",
                          site_name=state.get("site_names", {}).get(url, ""))

    def fake_card(title, kicker, date_label):
        state["cards"].append((title, kicker, date_label))
        return WEBP

    def fake_discovery(session, desk, topics, keys, now, env, index, generate, report):
        leads, failed = trends_main.find_news(session, topics, now, keys)
        report.providers_failed.extend(failed)
        if not leads and len(failed) >= 2:
            raise trends_main.Infra("every news provider failed")
        return leads
    monkeypatch.setattr(trends_main, "discover_leads", fake_discovery)
    monkeypatch.setattr(trends_main, "find_news", fake_find_news)
    monkeypatch.setattr(trends_main, "check_url", fake_check_url)
    monkeypatch.setattr(trends_main, "render_card", fake_card)

    def run(site, generate, argv=(), env=None, send=None):
        def default_send(token, chat_id, text, parse_mode=None):
            state["sent"].append((token, chat_id, text, parse_mode))
        def model(prompt, task='writing'):
            import html
            import re
            if task == 'grouping':
                result = json.loads(json.dumps(generate("You choose " + prompt)))
                for event in result.get('stories', []):
                    event.setdefault('development_date', event['event_date'])
                    event.setdefault('importance', 3)
                    event.setdefault('new_development', 'new facts')
                    event.setdefault('title', event.get('why','event'))
                return result
            if task == 'agreement':
                state.setdefault('agreement_prompts', []).append(prompt)
                if state.get('agreement_errors'):
                    raise state['agreement_errors'].pop(0)
                block = re.search(r'<sources>(.*?)</sources>', prompt, re.S).group(1)
                rows = json.loads(html.unescape(block))
                result = deepcopy(state.get('verdict') or {'agrees':True,'new_facts':True, 'sources':[
                    {'url':r['url'],'outlet':r.get('outlet') or r['url'].split('/')[2],
                     'origin':r['url'].split('/')[2]} for r in rows]})
                for position, entry in enumerate(result['sources']):
                    row = next((r for r in rows if r['url'] == entry.get('url')), rows[position])
                    entry.setdefault('evidence', list(range(1, min(8, len(row['passages'])) + 1)))
                return result
            if task == 'draft':
                from tr_testkit import claim_response
                state.setdefault('check_prompts', []).append(prompt)
                check = state['draft_checks'].pop(0) if state.get('draft_checks') else {'supported': True}
                if 'claims' in check:
                    return check
                issues = check.get('unsupported') or ([] if check['supported'] else ['unsupported detail'])
                return claim_response(prompt, issues)
            return generate(prompt)
        return trends_main.main(["--out", str(tmp_path / "out"), *argv], session=site, generate=model,
                                send=send or default_send, now=NOW, environ=env or ENV)

    state["run"] = run
    state["out"] = tmp_path / "out"
    return state


# ---- story shape ---------------------------------------------------------

def _shape(v):
    if isinstance(v, dict):
        return {k: _shape(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_shape(v[0])] if v else []
    return type(v).__name__


def test_assemble_story_matches_the_valid_fixture_shape():
    sources = [{"url": LEADS[0].url, "title": "Tanker seized", "outlet": "gcaptain.com"},
               {"url": LEADS[1].url, "title": "Talara seized", "outlet": "reuters.com"}]
    event = {"event_id":"evt_a", "event_date": "2026-12-03", "related": [{"slug": "older-story", "title": "Older"}]}
    draft = dict(DRAFT_A, paragraphs=["See [the earlier story](https://www.marineradar.com/trends/older-story).",
                                      "Reuters says the crew of 21 is safe."])
    cover = "https://cdn.marineradar.com/marineradar/trends/tanker-talara-seized-in-the-strait-of-hormuz/cover.webp"
    event["related"].append({"slug": "not-linked", "title": "Not linked"})
    story = trends_main.assemble_story(draft, event, sources, cover, NOW)
    expected = {k:v for k,v in FIXTURE.items() if k != "publishedAt"}
    expected.update(eventId="evt_a",status="confirmed",disputed=False)
    assert _shape(story) == _shape(expected)
    assert story["slug"] == "tanker-talara-seized-in-the-strait-of-hormuz"
    assert story["category"] == "marine-news"
    assert "publishedAt" not in story
    assert story["eventDate"] == "2026-12-03"
    assert story["source"] == {"name": "gcaptain.com", "url": LEADS[0].url}
    assert story["newsSources"] == sources
    assert story["cover16"] == {"url": cover, "alt": DRAFT_A["title"], "width": 1280, "height": 720}
    assert story["related"] == [{"slug": "older-story", "title": "Older"}]
    assert story["subjects"] == [{"kind": "place", "value": "strait of hormuz"}, {"kind": "keyword", "value": "talara"}]
    for key in ("tracking", "trackingSpec", "backtrack", "vesselMmsi", "track", "cover1"):
        assert story[key] is None
    assert story["tracks"] == []
    html = story["contentHtml"]
    assert html.startswith("<p>See <a href=\"https://www.marineradar.com/trends/older-story\"")
    assert "<figure" not in html and "<img" not in html, "the hero shows cover16; the body is paragraphs only"


def test_slug_is_ascii_words_cut_at_a_word_within_80():
    assert trends_main.make_slug("Tanker 'Talara' seized: Hormuz, again!") == "tanker-talara-seized-hormuz-again"
    assert trends_main.make_slug("Gdańsk port closure") == "gdansk-port-closure"
    long = trends_main.make_slug(" ".join(["shipping"] * 20))
    assert len(long) <= 80 and long.endswith("shipping") and "--" not in long
    assert trends_main.make_slug("Порт закрыт") == "marine-news"
    room = trends_main.make_slug(" ".join(["shipping"] * 20), reserve=len("-2026-12-03"))
    assert len(room + "-2026-12-03") <= 80 and room.endswith("shipping")


def test_retry_slug_stays_within_80_and_never_doubles_the_date():
    assert trends_main.retry_slug("Порт закрыт", "2026-12-03") == "marine-news-2026-12-03"
    long = trends_main.retry_slug(" ".join(["shipping"] * 20), "2026-12-03")
    assert len(long) <= 80 and long.endswith("shipping-2026-12-03")


def test_card_inputs_kicker_and_fallbacks():
    title, kicker, label = trends_main.card_inputs(DRAFT_A, "2026-12-04")
    assert (title, kicker, label) == (DRAFT_A["title"], "Strait of Hormuz", "4 Dec 2026")
    only_kw = dict(DRAFT_A, subjects=[{"kind": "keyword", "value": "Talara"}])
    assert trends_main.card_inputs(only_kw, "2026-12-04")[1] == "Talara"
    assert trends_main.card_inputs(dict(DRAFT_A, subjects=[]), "2026-12-04")[1] == "Maritime"
    cyr = dict(DRAFT_A, title="Танкер задержан")
    assert trends_main.card_inputs(cyr, "2026-12-04")[0] == DRAFT_A["summary"]
    assert trends_main.card_inputs(dict(cyr, summary="Танкер"), "2026-12-04")[0] == "Maritime news"


# ---- runs ----------------------------------------------------------------

def test_happy_path_publishes_one_story_and_reports_it(world):
    site = FakeSite()
    code = world["run"](site, gen([EVENT_A]), argv=["--live"])
    assert code == 0
    slug = "tanker-talara-seized-in-the-strait-of-hormuz"
    assert len(site.posts("/api/trends/media?")) == 1
    assert f"slug={slug}" in site.posts("/api/trends/media?")[0][1]
    live = site.bodies("/api/trends/stories")
    live = [b for b, c in zip(live, site.posts("/api/trends/stories")) if "dry=1" not in c[1]]
    assert len(live) == 1 and live[0]["slug"] == slug
    assert live[0]["cover16"]["url"] == f"https://cdn.marineradar.com/marineradar/trends/{slug}/cover.webp"
    assert [n["outlet"] for n in live[0]["newsSources"]] == ["gcaptain.com", "reuters.com"]
    assert world["cards"] == [(DRAFT_A["title"], "Strait of Hormuz", "3 Dec 2026")]
    [(token, chat, text, mode)] = world["sent"]
    assert (token, chat, mode) == (ENV["TELEGRAM_BOT_TOKEN"], "-100", "HTML")
    assert "DRY RUN" not in text
    assert DRAFT_A["title"] in text and f"https://www.marineradar.com/trends/{slug}" in text
    assert "gcaptain.com" in text and "reuters.com" in text


def test_dry_run_uploads_nothing_and_calls_publish_with_dry(world):
    site = FakeSite()
    assert world["run"](site, gen([EVENT_A])) == 0
    assert site.posts("/api/trends/media") == []
    posts = site.posts("/api/trends/stories")
    assert posts and all("?dry=1" in c[1] for c in posts)
    slug = "tanker-talara-seized-in-the-strait-of-hormuz"
    saved = json.loads((world["out"] / f"{slug}.json").read_text())
    assert saved["cover16"]["url"] == f"https://cdn.marineradar.com/marineradar/trends/{slug}/cover.webp"
    assert (world["out"] / f"{slug}.webp").read_bytes() == WEBP
    text = world["sent"][0][2]
    assert text.startswith("<b>DRY RUN</b>") and DRAFT_A["title"] in text


def test_duplicate_source_409_is_reported_and_the_run_continues(world):
    site = FakeSite(dry=[Resp(409, {"reason": "duplicate-source"}), Resp(200, {"ok": True, "would": "created"})])
    code = world["run"](site, gen([EVENT_A, EVENT_B]), argv=["--live"])
    assert code == 0
    live = [json.loads(c[2]["data"]) for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]
    assert [b["title"] for b in live] == [DRAFT_B["title"]]
    assert len(site.posts("/api/trends/media")) == 1, "the skipped story uploads no card"
    text = world["sent"][0][2]
    assert "duplicate-source" in text and DRAFT_A["title"] in text and DRAFT_B["title"] in text


def test_duplicate_slug_retries_once_with_the_event_date(world):
    site = FakeSite(dry=[Resp(409, {"reason": "duplicate-slug"}), Resp(200, {"ok": True, "would": "created"})])
    assert world["run"](site, gen([EVENT_A]), argv=["--live"]) == 0
    slug = "tanker-talara-seized-in-the-strait-of-hormuz-2026-12-03"
    dry = site.bodies("/api/trends/stories?dry=1")
    assert [b["slug"] for b in dry] == ["tanker-talara-seized-in-the-strait-of-hormuz", slug]
    assert f"slug={slug}" in site.posts("/api/trends/media?")[0][1]
    live = [json.loads(c[2]["data"]) for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]
    assert live[0]["slug"] == slug and live[0]["cover16"]["url"].endswith(f"/{slug}/cover.webp")


def test_second_duplicate_slug_is_skipped(world):
    site = FakeSite(dry=[Resp(409, {"reason": "duplicate-slug"})])
    assert world["run"](site, gen([EVENT_A]), argv=["--live"]) == 0
    assert len(site.posts("/api/trends/stories?dry=1")) == 2
    assert site.posts("/api/trends/media") == []
    assert "duplicate-slug" in world["sent"][0][2]


def test_separate_events_sharing_a_subject_both_publish(world):
    covered = {"slug": "talara-boarded-off-oman", "title": "Talara boarded off Oman",
               "publishedAt": "2026-12-02T09:00:00Z", "eventDate": "2026-12-02",
               "subjects": [{"kind": "keyword", "value": "talara"}], "sourceUrls": ["https://example.com/old"]}
    site = FakeSite(index=[covered])
    assert world["run"](site, gen([EVENT_A, EVENT_B]), argv=["--live"]) == 0
    live = [json.loads(c[2]["data"]) for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]
    assert [b["title"] for b in live] == [DRAFT_A["title"], DRAFT_B["title"]]


def test_unexpected_story_error_is_reported_and_the_run_continues(world, monkeypatch):
    calls = []

    def card(title, kicker, date_label):
        calls.append(title)
        if len(calls) == 1:
            raise OSError("disk full")
        return WEBP
    monkeypatch.setattr(trends_main, "render_card", card)
    site = FakeSite()
    assert world["run"](site, gen([EVENT_A, EVENT_B]), argv=["--live"]) == 0
    live = [json.loads(c[2]["data"]) for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]
    assert [b["title"] for b in live] == [DRAFT_B["title"]]
    assert "internal error: OSError" in world["sent"][0][2]


OLDER = {"slug": "talara-detained-near-hormuz", "title": "Talara detained near Hormuz",
         "publishedAt": "2026-11-20T08:00:00Z", "eventDate": "2026-11-20",
         "subjects": [{"kind": "keyword", "value": "talara"}], "sourceUrls": ["https://example.com/old"]}
OLDER_TEXT = "Talara was detained near Hormuz in November."


def _related_site():
    return FakeSite(index=[OLDER], related=[{k: OLDER[k] for k in ("slug", "title", "publishedAt")}],
                    pages={OLDER["slug"]: OLDER_TEXT})


def test_related_story_linked_publishes_with_only_linked_related(world):
    draft = dict(DRAFT_A, paragraphs=[
        "gCaptain reports Iranian forces seized the tanker Talara, which was "
        "[detained near Hormuz](https://www.marineradar.com/trends/talara-detained-near-hormuz) before.",
        "Reuters says the crew of 21 is safe."])
    site = _related_site()
    seen = []
    assert world["run"](site, gen([EVENT_A], drafts=(draft, DRAFT_B), seen=seen)) == 0
    assert "Link a related story below only if" in next(p for p in seen if p.startswith("You write"))
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert story["related"] == [{"slug": OLDER["slug"], "title": OLDER["title"]}]


def _writes(seen):
    return [p for p in seen if p.startswith("You write")]


def _sequence(*drafts):
    """Claude stub: selection returns EVENT_A; each writer call returns the next draft."""
    it = iter(drafts)

    def generate(prompt):
        if prompt.startswith("You choose"):
            return {"stories": [EVENT_A]}
        return json.loads(json.dumps(next(it)))
    return generate


LONG_SUMMARY = "Iranian forces seized the tanker Talara in the Strait of Hormuz on Wednesday, gCaptain and Reuters report. " * 2


def test_related_story_not_linked_still_publishes_without_a_retry(world):
    site = _related_site()
    seen = []
    assert world["run"](site, gen([EVENT_A], seen=seen)) == 0
    assert len(_writes(seen)) == 1
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert story["related"] == [] and "/trends/" not in story["contentHtml"]


def test_over_long_summary_is_rewritten_once_and_published(world):
    site = FakeSite()
    seen = []
    gen_ = _sequence(dict(DRAFT_A, summary=LONG_SUMMARY), DRAFT_A)
    assert world["run"](site, lambda p: (seen.append(p), gen_(p))[1]) == 0
    first, second = _writes(seen)
    assert "previous draft of this story was rejected" not in first
    assert (f"previous draft of this story was rejected: it was too long (summary: {len(LONG_SUMMARY.strip())} characters, "
            "limit 160)") in second
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert story["summary"] == DRAFT_A["summary"]


def test_over_long_twice_is_skipped_after_one_retry(world):
    site = FakeSite()
    seen = []
    long_ = dict(DRAFT_A, summary=LONG_SUMMARY, title="T" * 61)
    gen_ = _sequence(long_, long_)
    assert world["run"](site, lambda p: (seen.append(p), gen_(p))[1]) == 0
    assert len(_writes(seen)) == 2
    assert "title: 61 characters, limit 60" in _writes(seen)[1]
    assert site.posts("/api/trends/stories") == []
    assert "summary: " in world["sent"][0][2]


def test_no_retry_when_another_gate_also_fails(world):
    bad = dict(DRAFT_A, summary=LONG_SUMMARY, paragraphs=["gCaptain reports 99 crew were detained."])
    site = FakeSite()
    seen = []
    assert world["run"](site, gen([EVENT_A], drafts=(bad, DRAFT_B), seen=seen)) == 0
    assert len(_writes(seen)) == 1
    assert "facts: number not in any source: 99" in world["sent"][0][2]


@pytest.mark.parametrize("reason", ["invalid-json", "incomplete-response:max_tokens", "empty-response", "refusal:cyber"])
def test_malformed_claude_reply_skips_the_story_and_the_run_continues(world, reason):
    def generate(prompt):
        if prompt.startswith("You write") and "gcaptain.com" in prompt:
            raise ClaudeError(reason)
        return gen([EVENT_A, EVENT_B])(prompt)
    site = FakeSite()
    assert world["run"](site, generate, argv=["--live"]) == 0
    live = [json.loads(c[2]["data"]) for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]
    assert [b["title"] for b in live] == [DRAFT_B["title"]]
    assert f"writer: Claude reply unusable ({reason})" in world["sent"][0][2]


@pytest.mark.parametrize("reason", ["auth", "rate-limit", "timeout", "request-failed:overloaded",
                                    "Claude HTTP 529", "token-count-unavailable:HTTP 503"])
def test_claude_errors_in_writing_skip_only_that_event(world, reason):
    def generate(prompt):
        if prompt.startswith("You write") and "gcaptain.com" in prompt:
            raise ClaudeError(reason)
        return gen([EVENT_A, EVENT_B])(prompt)
    site = FakeSite()
    assert world["run"](site, generate, argv=["--live"]) == 0
    live = [json.loads(c[2]["data"]) for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]
    assert [b["title"] for b in live] == [DRAFT_B["title"]]
    text = world["sent"][0][2]
    assert f"writer: Claude error ({reason})" in text and "Run failed" not in text
    # A transport error is not a rejection: the event stays queued for the next run.
    event = next(row["value"] for (ns, _), row in site.desk.items()
                 if ns == "event" and LEADS[0].url in row["value"]["lead_urls"])
    assert event["needs_publish"] is True


@pytest.mark.parametrize("failure", [ClaudeError("overloaded"), ValueError("invalid agreement verdict")])
def test_agreement_failure_skips_only_that_event(world, monkeypatch, failure):
    real = trends_main.agreement
    def flaky(event, sources, generate=None):
        if any("gcaptain.com" in (s.final_url or s.url) for s in sources):
            raise failure
        return real(event, sources, generate=generate)
    monkeypatch.setattr(trends_main, "agreement", flaky)
    site = FakeSite()
    assert world["run"](site, gen([EVENT_A, EVENT_B]), argv=["--live"]) == 0
    live = [json.loads(c[2]["data"]) for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]
    assert [b["title"] for b in live] == [DRAFT_B["title"]]
    assert "agreement: " in world["sent"][0][2]


def test_unexpected_error_outside_a_story_reports_and_exits_1(world, monkeypatch, capsys):
    def boom(session, topics, now, keys):
        raise RuntimeError("https://secret.example/?key=SENTINEL-leak")
    monkeypatch.setattr(trends_main, "find_news", boom)
    assert world["run"](FakeSite(), gen([EVENT_A])) == 1
    text = world["sent"][0][2]
    assert "internal error: RuntimeError" in text and "SENTINEL-leak" not in text
    out = capsys.readouterr()
    assert "SENTINEL-leak" not in out.out + out.err


def test_site_index_unreachable_reports_and_exits_1_without_publishing(world):
    site = FakeSite(index_status=503)
    seen = []
    assert world["run"](site, gen([EVENT_A], seen=seen), argv=["--live"]) == 1
    assert [c for c in site.calls if c[0] == "POST"] == []
    assert seen == []
    text = world["sent"][0][2]
    assert "index" in text.lower() and "503" in text


def test_story_post_500_after_upload_is_reported_as_failed(world):
    site = FakeSite(live=[Resp(500)])
    assert world["run"](site, gen([EVENT_A, EVENT_B]), argv=["--live"]) == 0
    assert len(site.posts("/api/trends/media")) == 2
    assert len([c for c in site.posts("/api/trends/stories") if "dry=1" not in c[1]]) == 2
    text = world["sent"][0][2]
    assert "failed" in text.lower() and "500" in text


def test_zero_events_sends_the_no_story_line(world):
    site = FakeSite()
    assert world["run"](site, gen([])) == 0
    assert site.posts("/api/trends/stories") == []
    assert "No new qualifying story this run." in world["sent"][0][2]


@pytest.mark.parametrize("failure", [ClaudeError("overloaded"), ValueError("grouping must return events")])
def test_grouping_failure_skips_grouping_and_the_run_continues(world, failure):
    def generate(prompt):
        raise failure
    site = FakeSite()
    assert world["run"](site, generate, argv=["--live"]) == 0
    assert [c for c in site.calls if c[0] == "POST" and "/api/trends/stories" in c[1]] == []
    assert not [key for key in site.desk if key[0] == "seen"], "ungrouped leads are grouped again next run"
    assert "Grouping skipped this run (" in world["sent"][0][2]


def test_every_news_provider_failed_exits_1(world):
    world["leads"] = []
    world["failed"] = ["gemini", "openai", "scrapecreators: no key"]
    assert world["run"](FakeSite(), gen([EVENT_A])) == 1
    text = world["sent"][0][2]
    assert "gemini" in text and "openai" in text


def test_one_failed_provider_is_named_and_the_run_continues(world):
    world["failed"] = ["openai"]
    assert world["run"](FakeSite(), gen([EVENT_A])) == 0
    text = world["sent"][0][2]
    assert "openai" in text and DRAFT_A["title"] in text


def test_gate_failure_skips_the_story_with_its_reason(world):
    bad = dict(DRAFT_A, paragraphs=["gCaptain reports 99 crew were detained."])
    site = FakeSite()
    seen = []
    assert world["run"](site, gen([EVENT_A], drafts=(bad, DRAFT_B), seen=seen)) == 0
    assert len(_writes(seen)) == 1  # only the missing related link earns a retry
    assert site.posts("/api/trends/stories") == []
    assert "facts: number not in any source: 99" in world["sent"][0][2]


def test_wrapper_final_urls_are_never_sources(world):
    world["finals"] = {LEADS[1].url: "https://news.google.com/articles/abc"}
    seen = []
    site = FakeSite()
    assert world["run"](site, gen([EVENT_A], seen=seen)) == 0
    select_prompt = next(p for p in seen if p.startswith("You choose"))
    assert "news.google.com" not in select_prompt and "Talara seized" not in select_prompt
    for story in site.bodies("/api/trends/stories"):
        assert all("news.google.com" not in n["url"] and "reuters" not in n["url"] for n in story["newsSources"])


def test_empty_outlet_falls_back_to_the_final_host(world):
    site = FakeSite()
    assert world["run"](site, gen([EVENT_B])) == 0
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert [n["outlet"] for n in story["newsSources"]] == ["maritime-executive.com", "splash247.com"]


def test_follow_up_story_is_related_linked_and_its_text_fetched(world):
    older = {"slug": "talara-detained-near-hormuz", "title": "Talara detained near Hormuz",
             "publishedAt": "2026-11-20T08:00:00Z", "eventDate": "2026-11-20",
             "subjects": [{"kind": "keyword", "value": "talara"}], "sourceUrls": ["https://example.com/old"]}
    site = FakeSite(index=[older], related=[{k: older[k] for k in ("slug", "title", "publishedAt")}],
                    pages={older["slug"]: "Talara was detained near Hormuz in November."})
    draft = dict(DRAFT_A, paragraphs=[
        "gCaptain reports Iranian forces seized the tanker Talara again, after it was "
        "[detained near Hormuz](https://www.marineradar.com/trends/talara-detained-near-hormuz).",
        "Reuters says the crew of 21 is safe."])
    seen = []
    event = dict(EVENT_A, follow_up_of=older["slug"])
    assert world["run"](site, gen([event], drafts=(draft, DRAFT_B), seen=seen)) == 0
    write_prompt = next(p for p in seen if p.startswith("You write"))
    assert "follow_up_of: talara-detained-near-hormuz" in write_prompt
    assert 'slug="talara-detained-near-hormuz"' in write_prompt
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert story["related"] == [{"slug": older["slug"], "title": older["title"]}]
    assert 'href="https://www.marineradar.com/trends/talara-detained-near-hormuz"' in story["contentHtml"]
    assert any(c[1].endswith("/trends/talara-detained-near-hormuz") for c in site.calls if c[0] == "GET")


def test_telegram_failure_does_not_change_the_exit_code(world):
    def boom(*a, **kw):
        raise RuntimeError("telegram down")
    assert world["run"](FakeSite(), gen([EVENT_A]), send=boom) == 0
    assert world["run"](FakeSite(index_status=500), gen([EVENT_A]), send=boom) == 1


def test_secrets_never_reach_stdout(world, capsys):
    world["run"](FakeSite(), gen([EVENT_A]), argv=["--live"])
    world["run"](FakeSite(index_status=500), gen([EVENT_A]))
    out = capsys.readouterr()
    for name in ("TRENDS_PUBLISH_SECRET", "TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "SCRAPECREATORS_API_KEY"):
        assert ENV[name] not in out.out + out.err
    assert "SENTINEL" not in out.out + out.err


@pytest.mark.parametrize("bad_date", ["2026-11-30", "2026-12-05"])  # 4 days before the run's UTC date; after it
def test_stale_and_future_events_are_skipped_before_writing(world, bad_date):
    bad = dict(EVENT_A, event_date=bad_date)
    edge = dict(EVENT_B, event_date="2026-12-01", development_date="2026-12-03")  # exactly 3 days before: kept
    site = FakeSite()
    seen = []
    assert world["run"](site, gen([bad, edge], seen=seen)) == 0
    writes = [p for p in seen if p.startswith("You write")]
    assert len(writes) == 1 and "maritime-executive.com" in writes[0], "a stale event never reaches the writer"
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert story["title"] == DRAFT_B["title"]
    assert story["eventDate"] == DRAFT_B["event_date"]  # the writer's date, read from the full sources
    assert not any(DRAFT_A["title"] == body["title"] for body in site.bodies("/api/trends/stories"))


def test_run_date_is_utc(world, monkeypatch):
    # 2026-12-05 01:00 at UTC+5 is still 2026-12-04 in UTC, so a 2026-12-05 event is in the future
    from datetime import timedelta
    local = datetime(2026, 12, 5, 1, 0, tzinfo=timezone(timedelta(hours=5)))
    assert trends_main.stale_event("2026-12-05", local)
    assert not trends_main.stale_event("2026-12-01", local)
    assert trends_main.stale_event("2026-11-30", local)


def test_stale_lead_date_without_newer_page_date_fails_the_sources_gate(world, monkeypatch):
    original_check = trends_main.check_url
    def undated(session, url, **kwargs):
        result = original_check(session, url, **kwargs)
        if url == LEADS[0].url:
            result.published = None
        return result
    monkeypatch.setattr(trends_main, 'check_url', undated)
    world["leads"] = [Lead(**dict(vars(LEADS[0]), date="2026-11-26")), *LEADS[1:]]
    site = FakeSite()
    assert world["run"](site, gen([EVENT_A])) == 0
    assert site.posts("/api/trends/stories") == []
    assert "sources: stale source" in world["sent"][0][2]


@pytest.mark.parametrize("argv", [["--max-stories=0"], ["--max-stories=-1"], ["--max-stories=abc"],
                                  ["--max-stories="], ["--max-stories=2.5"], ["--max-stories=-x"],
                                  ["--max-stories", "-1"], ["--max-stories", "abc"], ["--max-stories", ""]])
def test_bad_max_stories_reports_and_exits_2(world, argv):
    site = FakeSite()
    seen = []
    assert world["run"](site, gen([EVENT_A], seen=seen), argv=argv) == 2
    assert site.calls == [] and seen == []
    text = world["sent"][0][2]
    assert "max-stories" in text and "positive integer" in text


# ---- report --------------------------------------------------------------

def test_report_escapes_and_caps_at_telegram_limit():
    rep = tr_report.Report(dry=False)
    rep.skip("A <b> & c", "facts: x < y")
    for i in range(200):
        rep.fail(f"Story {i} " + "x" * 50, "publish: site returned 500")
    text = rep.render()
    assert "A &lt;b&gt; &amp; c" in text and "x &lt; y" in text
    assert len(text) <= 4096
    plain = rep.render_text()
    assert "Skipped: A <b> & c (facts: x < y)" in plain and "&lt;" not in plain
    assert "Story 199" in plain  # the log copy is never truncated


def test_report_reaches_the_job_log_without_telegram(world, capsys):
    env = {k: v for k, v in ENV.items() if not k.startswith("TELEGRAM_")}
    assert world["run"](FakeSite(), gen([EVENT_A]), env=env) == 0
    out = capsys.readouterr().out
    assert "[trends] report:" in out and "[trends]   DRY RUN Trends pipeline" in out
    assert f"Would publish: {DRAFT_A['title']}" in out
    assert "[trends]   Grouping: 4 leads, 1 events (1 at importance 3+)." in out
    assert "2 leads rejected, grouping: no qualifying maritime event: Canal grounding; Bulker aground" in out
    assert "Telegram is not configured" in out


def test_low_importance_events_are_reported_as_skipped(world, capsys):
    assert world["run"](FakeSite(), gen([dict(EVENT_A, importance=2)])) == 0
    out = capsys.readouterr().out
    assert "Grouping: 4 leads, 1 events (0 at importance 3+)." in out
    assert "importance 2, needs 3+" in out
    assert "Would publish" not in out


# ---- workflow ------------------------------------------------------------

def test_workflow_contract():
    path = ROOT / ".github" / "workflows" / "trends-pipeline.yml"
    text = path.read_text()
    wf = yaml.load(text, Loader=yaml.BaseLoader)
    assert wf["on"]["schedule"] == [{"cron": "25 */6 * * *"}]
    inputs = wf["on"]["workflow_dispatch"]["inputs"]
    assert inputs["dry_run"]["type"] == "boolean" and inputs["dry_run"]["default"] == "true"
    assert inputs["max_stories"]["default"] == "6"
    assert wf["concurrency"] == {"group": "trends-pipeline", "cancel-in-progress": "false"}
    assert wf["permissions"] == {"contents": "read"}
    job = wf["jobs"]["publish"]
    assert list(wf["jobs"]) == ["publish"]
    assert job["environment"] == "production" and job["timeout-minutes"] == "40"
    assert job["env"]["LIVE"] == ("${{ vars.TRENDS_LIVE == 'true' && (github.event_name == 'schedule' || "
                                  "(github.event_name == 'workflow_dispatch' && inputs.dry_run == false)) }}")
    steps = job["steps"]
    assert steps[0]["uses"] == "Lascade-Co/actions/actions/seal@seal-v1"
    assert steps[-1] == {"if": "always()", "uses": "Lascade-Co/actions/actions/seal-upload@seal-v1"}
    infisical = next(s for s in steps if s.get("uses", "").startswith("Infisical/secrets-action"))
    assert infisical["uses"] == "Infisical/secrets-action@v1.0.16"
    assert {k: infisical["with"][k] for k in ("project-slug", "env-slug", "secret-path", "export-type")} == {
        "project-slug": "marine-web", "env-slug": "prod", "secret-path": "/trends-pipeline", "export-type": "env"}
    names = [s.get("uses") or s.get("name") for s in steps]
    assert "./.github/actions/fetch-ai" not in names
    run = next(s for s in steps if "trends_main.py" in s.get("run", ""))
    assert run["env"]["CLAUDE_API_KEY"] == "${{ secrets.CLAUDE_API_KEY }}"
    assert run["env"]["PYTHONPATH"] == "scripts/common:scripts/trends"
    assert '"$LIVE" = "true"' in run["run"] and "--live" in run["run"]
    # the = form, so a dash-led input value reaches main()'s own check instead of an argparse exit
    assert '"--max-stories=$MAX_STORIES"' in run["run"]
    upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact"))
    assert upload["with"]["name"] == "trends-preview" and upload["with"]["retention-days"] == "7"
    assert "env.LIVE != 'true'" in upload["if"]
    assert "seal-pack --allow-empty trends-preview out" in steps[steps.index(upload) - 1]["run"]
    mask = next(s for s in steps if s.get("name") == "Mask imported secrets")
    assert "TELEGRAM_CHAT_ID" not in mask["run"] and "TRENDS_PUBLISH_SECRET" in mask["run"]
    assert '"\\n" not in part and "\\r" not in part' in mask["run"]
    checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] == "false"
    sparse = checkout["with"]["sparse-checkout"].split()
    assert {"data", "scripts/common", "scripts/trends", "requirements.txt"} <= set(sparse)


# ---- event date and outlets ------------------------------------------------

def test_the_writers_event_date_replaces_the_selections(world):
    # TEXT_A says "on Wednesday" and the sources were published Thursday 3 Dec: Wednesday is 2 Dec
    site = FakeSite()
    assert world["run"](site, gen([EVENT_A], drafts=(dict(DRAFT_A, event_date="2026-12-02"), DRAFT_B))) == 0
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert story["eventDate"] == "2026-12-02"
    assert world["cards"] == [(DRAFT_A["title"], "Strait of Hormuz", "2 Dec 2026")]


def test_an_event_date_no_source_supports_skips_the_story(world):
    site = FakeSite()
    assert world["run"](site, gen([EVENT_A], drafts=(dict(DRAFT_A, event_date="2026-12-01"), DRAFT_B))) == 0
    assert site.posts("/api/trends/stories") == []
    assert "date: event date 2026-12-01 is not supported by any source" in world["sent"][0][2]


def test_unsupported_older_incident_date_skips_without_retry(world):
    site = _related_site()
    seen = []
    assert world["run"](site, gen([EVENT_A], drafts=(dict(DRAFT_A, event_date="2026-11-28"), DRAFT_B),
                                  seen=seen)) == 0
    assert len(_writes(seen)) == 1
    assert site.posts("/api/trends/stories") == []
    assert "date: event date 2026-11-28 is not supported" in world["sent"][0][2]


def test_outlets_use_the_page_site_name_and_source_urls_lose_tracking(world):
    world["site_names"] = {LEADS[0].url: "gCaptain", LEADS[1].url: "Reuters"}
    world["finals"] = {LEADS[1].url: LEADS[1].url + "?utm_source=openai"}
    site = FakeSite()
    seen = []
    assert world["run"](site, gen([EVENT_A], seen=seen)) == 0
    [story] = site.bodies("/api/trends/stories?dry=1")
    assert [n["outlet"] for n in story["newsSources"]] == ["gCaptain", "Reuters"]
    assert [n["url"] for n in story["newsSources"]] == [LEADS[0].url, LEADS[1].url]
    assert 'outlet="Reuters"' in _writes(seen)[0]


def test_new_story_payload_uses_event_identity_and_server_clock():
    event = {'event_date':'2026-12-03', 'event_id':'evt_a', 'status':'developing', 'disputed':False}
    story = trends_main.assemble_story(DRAFT_A, event, [{'url':LEADS[0].url,'title':'Tanker','outlet':'gCaptain'}], 'cover', NOW)
    assert 'publishedAt' not in story
    assert story['eventId'] == 'evt_a' and story['status'] == 'developing'


def test_followup_age_uses_new_development_after_old_incident(tmp_path):
    run = trends_main.Run(None,None,None,NOW,True,tmp_path,tr_report.Report(dry=True))
    event = {'event_date':'2026-11-20','development_date':'2026-12-04','follow_up_of':'old'}
    updated, gate = run.dated(event, {}, dict(DRAFT_A,event_date='2026-11-20'))
    assert updated['event_date'] == '2026-11-20'
    assert gate['development_date'] == '2026-12-04'


def test_single_named_blog_is_developing(world):
    world['leads'] = LEADS[:1]
    site = FakeSite()
    assert world['run'](site, gen([dict(EVENT_A,lead_ids=[1])]), argv=['--live']) == 0
    [story] = [b for b in site.bodies('/api/trends/stories') if b['slug'] == trends_main.make_slug(DRAFT_A['title'])][-1:]
    assert story['status'] == 'developing' and not story['disputed']
    assert 'publishedAt' not in story
    assert any(v['value'].get('published_slug') == story['slug'] for (ns,_),v in site.desk.items() if ns=='event')


def test_official_alone_confirms(world):
    from copy import deepcopy
    official = deepcopy(LEADS[0])
    official.url = "https://www.ukmto.org/advisory"
    official.outlet = "UKMTO"
    official.official = True
    world['leads'] = [official]
    site = FakeSite()
    assert world['run'](site, gen([dict(EVENT_A,lead_ids=[1])],drafts=(DRAFT_A,DRAFT_A)), argv=['--live']) == 0
    assert site.bodies('/api/trends/stories')[-1]['status'] == 'confirmed'


def test_dry_state_never_consumes_live_seen_or_changes_live_story(world):
    site = FakeSite()
    site.desk[('seen', LEADS[0].url)] = {'value':{'first_seen':'original'},'expiresAt':None}
    assert world['run'](site, gen([EVENT_A])) == 0
    assert site.desk[('seen',LEADS[0].url)]['value'] == {'first_seen':'original'}
    assert any(ns=='dry:event' for ns,_ in site.desk)
    assert not [call for call in site.calls if call[0]=='PATCH']
    assert not [call for call in site.posts('/api/trends/stories') if '?dry=1' not in call[1]]
    assert any('/api/trends/spend?' in call[1] for call in site.calls)


def test_daily_ceiling_also_applies_to_dry_preview(world):
    site = FakeSite(index=[{'slug':f'old{i}', 'eventId':f'old{i}', 'publishedAt':'2026-12-04T01:00:00Z'} for i in range(19)])
    assert world['run'](site, gen([EVENT_A,EVENT_B])) == 0
    assert len(site.bodies('/api/trends/stories?dry=1')) == 1


def test_unsupported_draft_gets_only_one_rewrite(world):
    world['draft_checks'] = [{'supported':False}, {'supported':False}]
    seen=[]
    site=FakeSite()
    assert world['run'](site,gen([EVENT_A],seen=seen)) == 0
    assert len(_writes(seen))==2
    assert not site.bodies('/api/trends/stories')


def test_measurement_records_unpublished_benchmark_for_coverage(world):
    bad = dict(DRAFT_A, paragraphs=['gCaptain reports 99 crew were detained.'])
    site=FakeSite()
    assert world['run'](site,gen([EVENT_A],drafts=(bad,DRAFT_B))) == 0
    rows=[v['value'] for (ns,_),v in site.desk.items() if ns=='dry:benchmark']
    assert any(row.get('benchmark') for row in rows)


def test_page_modified_time_promotes_old_search_lead_to_current_development(tmp_path, monkeypatch):
    old=lead('https://example.com/corrected','Example')
    old.date='2026-11-26'
    result=LinkResult(old.url,old.url,200,True,'ok',TEXT_A,'2026-11-26T01:00:00Z',modified='2026-12-04T10:00:00Z')
    monkeypatch.setattr(trends_main,'check_url',lambda *a,**k:result)
    run=trends_main.Run(None,None,None,NOW,True,tmp_path,tr_report.Report(dry=True))
    [(new,_)]=run.gated_leads([old])
    assert new.development_date=='2026-12-04'
    assert new.published_at=='2026-11-26T01:00:00Z'


def test_official_redirect_to_blog_loses_authority(tmp_path, monkeypatch):
    official=lead('https://www.ukmto.org/advisory','UKMTO')
    official.official=True
    result=LinkResult(official.url,'https://example.com/news',200,True,'ok',TEXT_A,'2026-12-04')
    monkeypatch.setattr(trends_main,'check_url',lambda *a,**k:result)
    run=trends_main.Run(None,None,None,NOW,True,tmp_path,tr_report.Report(dry=True))
    [(new,_)]=run.gated_leads([official])
    assert not new.official


def test_benchmark_preserves_original_report_time_on_update(world):
    from copy import deepcopy
    world['leads'] = [deepcopy(LEADS[0])]
    world['leads'][0].published_at='2026-12-04T11:00:00Z'
    site=FakeSite()
    site.desk['dry:benchmark',LEADS[0].url]={'value':{
        'event_id':'old','published_at':'2026-12-03T08:00:00Z','benchmark':True,'importance':3},'expiresAt':None}
    assert world['run'](site,gen([dict(EVENT_A,lead_ids=[1])]))==0
    assert site.desk['dry:benchmark',LEADS[0].url]['value']['published_at']=='2026-12-03T08:00:00Z'


def test_generic_official_pdf_groups_using_verified_text(world,monkeypatch):
    from tr_links import pdf_text
    from copy import deepcopy
    official=deepcopy(LEADS[0])
    official.url='https://www.ukmto.org/advisory.pdf'
    official.title='UKMTO advisory'
    official.outlet='UKMTO'
    extracted=pdf_text((HERE/'fixtures/ukmto_advisory_023-25.pdf').read_bytes())
    world['leads']=[official]
    monkeypatch.setattr(trends_main,'check_url',lambda session,url,source=True:
        LinkResult(url,url,200,True,'PDF',extracted,'2026-12-03'))
    seen=[]
    assert world['run'](FakeSite(),gen([],seen=seen))==0
    prompt=next(p for p in seen if p.startswith('You choose'))
    import html
    assert extracted[:100] in html.unescape(prompt).replace('\\n','\n')


@pytest.mark.parametrize(('configured', 'expected'), [(None, 1880), ('', 1880), ('2000', 2000), ('bad', 0), ('0', 0)])
def test_runtime_scrape_rate_default_override_and_invalid(world, monkeypatch, configured, expected):
    seen = []
    def discover(session, *args):
        seen.append(session.scrape_credit_micros)
        return []
    monkeypatch.setattr(trends_main, 'discover_leads', discover)
    env = dict(ENV)
    if configured is not None:
        env['SCRAPECREATORS_CREDIT_MICROS'] = configured
    assert world['run'](FakeSite(), gen([]), env=env) == 0
    assert seen == [expected]


def test_writer_corrected_incident_date_persists_in_desk_and_next_group(world):
    from tr_events import group_events
    site = FakeSite()
    revised = dict(DRAFT_A, event_date='2026-12-02')
    assert world['run'](site, gen([EVENT_A], drafts=(revised, DRAFT_B)), argv=['--live']) == 0
    stories = [json.loads(kw['data']) for method, url, kw in site.calls
               if method == 'POST' and url.endswith('/api/trends/stories')]
    assert stories[0]['eventDate'] == '2026-12-02'
    event = site.desk['event', stories[0]['eventId']]['value']
    assert event['event_date'] == '2026-12-02'
    grouped = group_events([LEADS[0]], [], [event], now=NOW,
                          generate=lambda *args, **kwargs: {'events': [{
                              'lead_ids': [1], 'event_date': '2026-12-03',
                              'development_date': '2026-12-04', 'importance': 3}]})
    assert grouped[0]['event_date'] == '2026-12-02'


def test_rejected_grouping_feed_version_is_seen_but_updated_item_reenters(world, monkeypatch):
    from tr_feeds import discover
    from tr_testkit import Fake, Resp
    from tr_desk import DeskClient
    from tr_site import SiteClient
    from types import SimpleNamespace
    feed = {'name': 'Trade News', 'url': 'https://feed.test/rss', 'type': 'rss', 'official': False}
    def rss(updated):
        return f'<rss><channel><item><guid>routine-1</guid><title>Company earnings</title><link>https://a.com/routine</link><pubDate>{updated}</pubDate></item></channel></rss>'
    site = FakeSite()
    desk = DeskClient(SiteClient(site, ENV['MARINERADAR_SITE_ORIGIN'], ENV['TRENDS_PUBLISH_SECRET']))
    http = Fake({'feed.test/rss': Resp(text=rss('2026-12-04T11:00:00Z'))})
    initial = discover(http, [feed], desk, NOW)
    world['leads'] = [SimpleNamespace(**{**initial[0], 'date': '2026-12-04', 'topic': ''})]
    monkeypatch.setattr(trends_main, 'discover_leads', lambda *args: world['leads'])
    assert world['run'](site, gen([]), argv=['--live']) == 0
    seen = desk.get('seen', initial[0]['seen_key'])
    assert seen and seen['reason'] and seen['updated'] == '2026-12-04T11:00:00Z'
    assert discover(http, [feed], desk, NOW) == []
    updated = Fake({'feed.test/rss': Resp(text=rss('2026-12-04T12:00:00Z'))})
    assert len(discover(updated, [feed], desk, NOW)) == 1


def test_low_importance_event_is_seen_without_replay_state(world):
    site = FakeSite()
    event = {**EVENT_A, 'importance': 2}
    assert world['run'](site, gen([event]), argv=['--live']) == 0
    assert not [row for (ns, key), row in site.desk.items() if ns == 'event']
    assert site.desk['seen', LEADS[0].url]['value']['reason']


def test_rejected_undated_source_is_skipped_until_its_text_changes(world, monkeypatch):
    from types import SimpleNamespace
    site = FakeSite()
    item = SimpleNamespace(url='https://a.com/undated', title='Routine update', outlet='A', date=None,
                           provider='feed', topic='')
    world['leads'] = [item]
    monkeypatch.setattr(trends_main, 'discover_leads', lambda *args: world['leads'])
    content = {'text': 'Routine vessel update without any date.'}
    monkeypatch.setattr(trends_main, 'check_url', lambda session, url, source=True:
                        LinkResult(url, url, 200, True, '', content['text'], None))
    assert world['run'](site, gen([]), argv=['--live']) == 0
    def must_not_group(prompt):
        raise AssertionError('same rejected source version grouped twice')
    assert world['run'](site, must_not_group, argv=['--live']) == 0
    content['text'] = 'Updated report: a tanker collided with the vessel.'
    grouped = []
    assert world['run'](site, gen([], seen=grouped), argv=['--live']) == 0
    assert len(grouped) == 1


@pytest.mark.parametrize('provider', ['recheck', 'feed'])
def test_rejected_version_reenters_when_feed_or_observed_change_time_advances(world, monkeypatch, provider):
    from types import SimpleNamespace
    site = FakeSite()
    item = SimpleNamespace(url='https://a.com/corrected', title='Correction', outlet='A', date='2026-12-04',
                           provider=provider, topic='', updated='2026-12-04T11:00:00Z',
                           published_at='2026-12-03T10:00:00Z', development_date='2026-12-04')
    world['leads'] = [item]
    monkeypatch.setattr(trends_main, 'discover_leads', lambda *args: world['leads'])
    monkeypatch.setattr(trends_main, 'check_url', lambda session, url, source=True:
                        LinkResult(url, url, 200, True, '', 'A corrected maritime report.',
                                   '2026-12-03T10:00:00Z', modified='2026-12-04T11:00:00Z'))
    assert world['run'](site, gen([]), argv=['--live']) == 0
    item.updated = '2026-12-04T12:00:00Z'
    prompts = []
    assert world['run'](site, gen([], seen=prompts), argv=['--live']) == 0
    assert len(prompts) == 1

    assert item.updated == '2026-12-04T12:00:00Z'


def test_published_source_versions_do_not_trigger_another_grouping_call(world):
    site = FakeSite()
    assert world['run'](site, gen([EVENT_A]), argv=['--live']) == 0
    def no_more_paid_grouping(prompt):
        raise AssertionError('published unchanged source version reached model')
    assert world['run'](site, no_more_paid_grouping, argv=['--live']) == 0
    assert len([1 for method, url, kw in site.calls if method == 'POST' and url.endswith('/api/trends/stories')]) == 1


def test_accepted_seen_version_keeps_unfinished_event_retryable(world):
    site = FakeSite(media=Resp(500))
    assert world['run'](site, gen([EVENT_A]), argv=['--live']) == 0
    event = next(row['value'] for (ns, key), row in site.desk.items() if ns == 'event')
    assert event['needs_publish'] is True
    site.media = None
    seen_prompts = []
    assert world['run'](site, gen([EVENT_A], seen=seen_prompts), argv=['--live']) == 0
    assert any(prompt.startswith('You choose') for prompt in seen_prompts)
    assert len([1 for method, url, kw in site.calls if method == 'POST' and url.endswith('/api/trends/stories')]) == 1


def test_processed_version_keeps_changed_text_and_new_observed_dates(world, monkeypatch):
    site = FakeSite()
    world['leads'] = LEADS[:2]
    assert world['run'](site, gen([EVENT_A]), argv=['--live']) == 0
    original_check = trends_main.check_url
    def changed_text(session, url, source=True):
        result = original_check(session, url, source=source)
        result.text += ' A new casualty report arrived.'
        return result
    monkeypatch.setattr(trends_main, 'check_url', changed_text)
    prompts = []
    assert world['run'](site, gen([], seen=prompts), argv=['--live']) == 0
    assert any(prompt.startswith('You choose') for prompt in prompts)


def test_index_prevents_duplicate_after_publish_succeeds_but_desk_write_fails(world):
    import requests
    class FailFinalState(FakeSite):
        fail = True
        def request(self, method, url, **kw):
            if method == 'PUT' and '/api/trends/desk' in url:
                payload = json.loads(kw['data'])
                if self.fail and payload['ns'] == 'event' and payload['value'].get('published_slug'):
                    raise requests.ConnectionError('lost final state write')
            return super().request(method, url, **kw)
    site = FailFinalState()
    assert world['run'](site, gen([EVENT_A]), argv=['--live']) == 1
    published = [json.loads(kw['data']) for method, url, kw in site.calls
                 if method == 'POST' and url.endswith('/api/trends/stories')]
    assert len(published) == 1
    event_id = published[0]['eventId']
    assert not site.desk['event', event_id]['value'].get('published_slug')
    site.fail = False
    world['verdict'] = {'agrees': True, 'new_facts': False, 'sources': [
        {'url': LEADS[0].url, 'outlet': 'gCaptain', 'origin': 'gCaptain'},
        {'url': LEADS[1].url, 'outlet': 'Reuters', 'origin': 'Reuters'}]}
    prompts = []
    assert world['run'](site, gen([EVENT_A], seen=prompts), argv=['--live']) == 0
    assert not [p for p in prompts if p.startswith('You write')]
    assert len([1 for method, url, kw in site.calls if method == 'POST' and url.endswith('/api/trends/stories')]) == 1
    saved = site.desk['event', event_id]['value']
    assert saved['published_slug'] == published[0]['slug'] and saved['needs_publish'] is False


def test_pending_leads_remain_retryable_without_needs_publish_flag(world):
    site = FakeSite()
    assert world['run'](site, gen([EVENT_A]), argv=['--live']) == 0
    event = next(row['value'] for (ns, key), row in site.desk.items() if ns == 'event')
    event.pop('needs_publish', None)
    event['pending_leads'] = event['leads'][:1]
    prompts = []
    assert world['run'](site, gen([], seen=prompts), argv=['--live']) == 0
    assert any(prompt.startswith('You choose') for prompt in prompts)


@pytest.mark.parametrize('text,stop,reason', [
    ('', 'end_turn', 'empty-response'),
    ('not JSON', 'end_turn', 'invalid-json'),
    ('{"partial":', 'max_tokens', 'incomplete-response:max_tokens'),
])
def test_real_claude_transport_bad_draft_skips_only_affected_story(world, text, stop, reason):
    from tr_budget import ClaudeClient
    from test_tr_budget import setup
    _, metered, ledger, raw = setup()
    raw.routes['anthropic'] = Resp(payload={
        'content': [{'type': 'text', 'text': text}], 'stop_reason': stop,
        'usage': {'input_tokens': 100, 'output_tokens': 10}})
    client = ClaudeClient(metered, 'fixture')
    def generate(prompt):
        if prompt.startswith('You choose'):
            return {'stories': [EVENT_A, EVENT_B]}
        if 'gcaptain.com' in prompt:
            return client.generate_json(prompt, task='writing')
        return DRAFT_B
    site = FakeSite()
    assert world['run'](site, generate, argv=['--live']) == 0
    live = [json.loads(kw['data']) for method, url, kw in site.calls
            if method == 'POST' and url.endswith('/api/trends/stories')]
    assert len(live) == 1 and live[0]['title'] == DRAFT_B['title']
    assert reason in world['sent'][0][2]
    assert len([call for call in ledger.calls if '/settle' in call[1]]) == 1


def test_scrapecreators_refusal_is_reported_once_per_run(world, monkeypatch):
    def discovery(session, desk, topics, keys, now, env, index, generate, report):
        session.refused['scrapecreators'] = 402
        report.providers_failed.extend(['scrapecreators', 'scrapecreators'])
        return []
    monkeypatch.setattr(trends_main, 'discover_leads', discovery)
    assert world['run'](FakeSite(), gen([])) == 0
    text = world['sent'][0][2]
    assert text.count('scrapecreators refused requests this run (HTTP 402') == 1
    assert text.count('News providers failed: scrapecreators') == 1


def test_daily_writing_limit_stops_writing_quietly_and_keeps_events_queued(world):
    from tr_budget import DailyLimitError
    seen = []
    def generate(prompt):
        if prompt.startswith("You write"):
            seen.append(prompt)
            raise DailyLimitError('writing')
        return gen([EVENT_A, EVENT_B])(prompt)
    site = FakeSite()
    assert world['run'](site, generate, argv=['--live']) == 0
    assert len(seen) == 1, "after the limit, later events do not reach the writer this run"
    assert not site.posts('/api/trends/stories')
    events = [row['value'] for (ns, _), row in site.desk.items() if ns == 'event']
    assert len(events) == 2 and all(e['needs_publish'] for e in events)
    assert world['sent'][0][2].count('Daily Claude limit reached for writing') == 1
    assert 'Run failed' not in world['sent'][0][2]
    # Later runs the same UTC day stay quiet: no second notice.
    assert world['run'](site, generate, argv=['--live']) == 0
    assert 'Daily Claude limit' not in world['sent'][1][2]


def test_daily_grouping_limit_skips_grouping_without_marking_leads_seen(world):
    from tr_budget import DailyLimitError
    def generate(prompt):
        raise DailyLimitError('grouping')
    site = FakeSite()
    assert world['run'](site, generate, argv=['--live']) == 0
    assert not [key for key in site.desk if key[0] in ('seen', 'event')]
    assert 'Daily Claude limit reached for grouping' in world['sent'][0][2]


def test_rejected_event_is_not_regrouped_or_rewritten_on_unchanged_runs(world):
    # The reviewer's regression: an unchanged event that a gate rejected must not cost grouping and
    # Sonnet writing on every run.
    bad = dict(DRAFT_A, paragraphs=["gCaptain reports 99 crew were detained."])
    site = FakeSite()
    prompts = []
    for _ in range(4):
        assert world["run"](site, gen([EVENT_A], drafts=(bad, DRAFT_B), seen=prompts), argv=["--live"]) == 0
    assert len([p for p in prompts if p.startswith("You choose")]) == 1
    assert len(_writes(prompts)) == 1
    event = next(row["value"] for (ns, _), row in site.desk.items() if ns == "event")
    assert event["needs_publish"] is False
    assert event["rejected"]["reason"].startswith("facts: number not in any source: 99")
    assert set(event["rejected"]["judged"]) == {LEADS[0].url, LEADS[1].url}
    assert all(row["value"].get("reason") for (ns, _), row in site.desk.items() if ns == "seen")
    assert "facts: number not in any source" in world["sent"][0][2]
    assert "facts: number not in any source" not in world["sent"][-1][2]


def test_rejected_event_reopens_for_a_genuinely_new_source(world):
    bad = dict(DRAFT_A, paragraphs=["gCaptain reports 99 crew were detained."])
    site = FakeSite()
    prompts = []
    assert world["run"](site, gen([EVENT_A], drafts=(bad, DRAFT_B), seen=prompts), argv=["--live"]) == 0
    # The same leads again: nothing to do.
    assert world["run"](site, gen([EVENT_A], seen=prompts), argv=["--live"]) == 0
    assert len(_writes(prompts)) == 1
    # A new outlet reports the same incident: grouping sees only the new lead and joins it to the event.
    new = lead("https://www.bbc.com/news/talara", "bbc.com", "Talara seized")
    TEXTS[new.url] = TEXT_A
    try:
        world["leads"] = [*LEADS, new]
        event_id = next(row["value"]["event_id"] for (ns, _), row in site.desk.items() if ns == "event")
        reopened = {"lead_ids": [1], "event_id": event_id, "event_date": "2026-12-03", "follow_up_of": None,
                    "why": "seizure"}
        assert world["run"](site, gen([reopened], seen=prompts), argv=["--live"]) == 0
    finally:
        del TEXTS[new.url]
    choose = [p for p in prompts if p.startswith("You choose")]
    assert len(choose) == 2 and "bbc.com" in choose[-1] and "reuters.com" not in choose[-1]
    assert len(_writes(prompts)) == 2, "the new source re-opens the event for writing"
    event = next(row["value"] for (ns, _), row in site.desk.items()
                 if ns == "event" and new.url in row["value"]["lead_urls"])
    assert "rejected" not in event


def test_publication_rule_rejection_is_recorded_and_not_rejudged(world):
    world["leads"] = LEADS[:1]
    world["verdict"] = {"agrees": False, "new_facts": True, "sources": [
        {"url": LEADS[0].url, "outlet": "gCaptain", "origin": "gCaptain"}]}
    site = FakeSite()
    prompts = []
    for _ in range(3):
        assert world["run"](site, gen([dict(EVENT_A, lead_ids=[1])], seen=prompts), argv=["--live"]) == 0
    assert len([p for p in prompts if p.startswith("You choose")]) == 1
    assert not _writes(prompts)
    event = next(row["value"] for (ns, _), row in site.desk.items() if ns == "event")
    assert event["rejected"]["reason"].startswith("publication rule:")
    assert event["needs_publish"] is False


def test_desk_value_refused_as_too_large_skips_only_that_event(world):
    from tr_testkit import Resp as R
    class Refuses(FakeSite):
        def request(self, method, url, **kw):
            if method == 'PUT' and '/api/trends/desk' in url:
                body = json.loads(kw['data'])
                if body['ns'] == 'event' and LEADS[0].url in body['value'].get('lead_urls', []):
                    self.calls.append((method, url, kw))
                    return R(413)
            return super().request(method, url, **kw)
    site = Refuses()
    assert world['run'](site, gen([EVENT_A, EVENT_B]), argv=['--live']) == 0
    live = [json.loads(c[2]['data']) for c in site.posts('/api/trends/stories') if 'dry=1' not in c[1]]
    assert [b['title'] for b in live] == [DRAFT_B['title']]
    assert 'desk state too large to save' in world['sent'][0][2]


@pytest.mark.parametrize("status,rejected", [(409, True), (422, True), (429, False), (401, False)])
def test_only_site_gate_statuses_reject_an_event(world, status, rejected):
    site = FakeSite()
    site.dry = [Resp(status, {"reason": "duplicate-source"})]
    assert world["run"](site, gen([EVENT_A]), argv=["--live"]) == 0
    event = next(row["value"] for (ns, _), row in site.desk.items() if ns == "event")
    assert ("rejected" in event) is rejected
    assert event["needs_publish"] is (not rejected)


def test_event_with_repeatedly_unusable_writer_replies_is_parked_until_a_new_lead(world):
    writes = []
    def generate_for(events):
        inner = gen(events)
        def generate(prompt):
            if prompt.startswith("You write"):
                writes.append(prompt)
                raise ClaudeError("invalid-json")
            return inner(prompt)
        return generate
    site = FakeSite()
    for run in range(5):
        assert world["run"](site, generate_for([EVENT_A]), argv=["--live"]) == 0
        event = next(row["value"] for (ns, _), row in site.desk.items() if ns == "event")
        if run < 2:
            assert event["needs_publish"] is True and event["claude_attempts"]["count"] == run + 1
    assert len(writes) == 3, "three failed attempts on the same sources, then parked"
    assert event["needs_publish"] is False and "claude_attempts" not in event
    assert event["rejected"]["reason"] == "claude: writer: Claude reply unusable (invalid-json)"
    assert set(event["rejected"]["judged"]) == {LEADS[0].url, LEADS[1].url}
    # A genuinely new source re-opens it, with a fresh attempt count.
    new = lead("https://www.bbc.com/news/talara", "bbc.com", "Talara seized")
    TEXTS[new.url] = TEXT_A
    try:
        world["leads"] = [*LEADS, new]
        reopened = {"lead_ids": [1], "event_id": event["event_id"], "event_date": "2026-12-03",
                    "follow_up_of": None, "why": "seizure"}
        assert world["run"](site, generate_for([reopened]), argv=["--live"]) == 0
    finally:
        del TEXTS[new.url]
    assert len(writes) == 4
    event = next(row["value"] for (ns, _), row in site.desk.items() if ns == "event")
    assert "rejected" not in event and event["claude_attempts"]["count"] == 1


def test_claude_attempt_count_restarts_when_the_judged_sources_change(world, monkeypatch):
    calls = []
    def failing(event, sources, generate=None):
        calls.append(1)
        raise ClaudeError("overloaded")
    monkeypatch.setattr(trends_main, "agreement", failing)
    site = FakeSite()
    for _ in range(2):
        assert world["run"](site, gen([EVENT_A]), argv=["--live"]) == 0
    event = next(row["value"] for (ns, _), row in site.desk.items() if ns == "event")
    assert event["claude_attempts"]["count"] == 2
    # A changed page is a new judged set: the count starts again instead of parking the event.
    original = trends_main.check_url
    def changed(session, url, source=True):
        result = original(session, url, source=source)
        if url == LEADS[0].url:
            result.text += " Updated: the crew are reported safe."
        return result
    monkeypatch.setattr(trends_main, "check_url", changed)
    assert world["run"](site, gen([EVENT_A]), argv=["--live"]) == 0
    event = next(row["value"] for (ns, _), row in site.desk.items() if ns == "event")
    assert "rejected" not in event and event["needs_publish"] is True
    assert event["claude_attempts"]["count"] == 1
    assert len(calls) == 3
