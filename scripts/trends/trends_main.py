"""Trends pipeline: find maritime news, have Claude write Trends stories, gate them, render a card, publish.

Dry unless --live: a dry run uploads no media, calls the publish endpoint with ?dry=1 and writes each
story's JSON and card to --out for the sealed preview. Exit 1 only for infrastructure failures (site
index unreachable, Claude unavailable, every news provider failed) and 2 for a --max-stories that is not a
positive integer; story-level failures (including stale events) are reported and the run continues.
"""
import argparse
import json
import os
import re
import sys
import traceback
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

import claude_api
from claude_api import ClaudeError
from notify import telegram_send
from tr_card import fold, render_card
from tr_gates import check_story
from tr_links import WRAPPER_HOSTS, check_url
from tr_news import PROVIDERS, find_news, strip_tracking
from tr_report import Report
from tr_site import SiteClient, SiteError
from tr_writer import LINK, SITE_TREND, select, to_html, write

ROOT = Path(__file__).resolve().parents[2]
TOPICS = ROOT / "data" / "trends_topics.json"
SITE_DEFAULT = "https://www.marineradar.com"
CDN = "https://cdn.marineradar.com/marineradar/trends"
COVER_NAME = "cover.webp"
CATEGORY = "marine-news"
INDEX_DAYS = 30
RELATED_MAX = 4
SUBJECTS_MAX = 40  # the site's subjects query limit
SLUG_MAX = 80
EVENT_MAX_AGE_DAYS = 3  # an event older than this (or after the run's UTC date) is not news any more
CHECK_WORKERS = 8
CARD_W, CARD_H = 1280, 720
# Claude replies that are unusable for this one story; every other ClaudeError is infrastructure.
MALFORMED_REPLY = ("invalid-json", "incomplete-response", "empty-response")


class Infra(Exception):
    """An infrastructure failure: the run reports it and exits 1."""


# ---- pure helpers ------------------------------------------------------------

def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_slug(title: str, *, reserve: int = 0) -> str:
    """Lowercase ASCII words of the title joined by '-', at most 80 - `reserve` characters, cut at a word."""
    ascii_text = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", ascii_text.replace("'", ""))
    slug = ""
    for w in words:
        nxt = f"{slug}-{w}" if slug else w
        if len(nxt) > SLUG_MAX - reserve:
            break
        slug = nxt
    return slug or "marine-news"


def retry_slug(title: str, event_date: str) -> str:
    """The one retry after a duplicate slug: the base slug, shortened at a word to leave room, plus the date."""
    suffix = f"-{event_date}"
    return make_slug(title, reserve=len(suffix)) + suffix


def date_label(event_date: str) -> str:
    d = date.fromisoformat(event_date)
    return f"{d.day} {d.strftime('%b %Y')}"


def card_inputs(draft: dict, event_date: str) -> tuple[str, str, str]:
    """(title, kicker, date label) for the headline card."""
    title = draft["title"]
    if not fold(title):
        title = draft.get("summary", "") if fold(draft.get("summary", "")) else "Maritime news"
    subjects = draft.get("subjects") or []
    kicker = next((s["value"] for s in subjects if s.get("kind") == "place"), None) \
        or next((s["value"] for s in subjects if s.get("kind") == "keyword"), None) or "Maritime"
    return title, kicker, date_label(event_date)


LENGTH_FAILURES = ("title:", "summary:")


def length_retry_note(failures: list[str]) -> str:
    """Our own retry text for length-only failures, e.g. "summary: 166 characters, limit 160"."""
    return ("it was too long (" + "; ".join(failures) + "). Write the story again and keep the title and "
            "summary within their limits.")


def stale_event(event_date: str, now: datetime) -> bool:
    """True when the event is more than EVENT_MAX_AGE_DAYS before the run's UTC date, or after it."""
    today = now.astimezone(timezone.utc).date()
    age = (today - date.fromisoformat(event_date)).days
    return age < 0 or age > EVENT_MAX_AGE_DAYS


def positive_int(raw: str) -> int | None:
    return int(raw) if re.fullmatch(r"[0-9]+", raw or "") and int(raw) > 0 else None


def cover_url(slug: str) -> str:
    return f"{CDN}/{slug}/{COVER_NAME}"


def _subjects(draft: dict) -> list[dict]:
    out = []
    for s in draft.get("subjects") or []:
        item = {"kind": s["kind"], "value": s["value"].strip().lower()}
        if item["value"] and item not in out:
            out.append(item)
    return out


def _linked_slugs(paragraphs) -> set[str]:
    return {m.group(2)[len(SITE_TREND):] for p in paragraphs for m in LINK.finditer(p)
            if m.group(2).startswith(SITE_TREND)}


def assemble_story(draft, event, sources, cover, now, *, slug=None) -> dict:
    """A TrendStory (marine_radar_blog lib/trendStory.mjs) from a gated draft.

    `sources` are the gated news sources as {url, title, outlet}, first one credited as `source`;
    `event` carries `event_date` and `related` ([{slug, title}] the story may link to). The story's
    `related` keeps only the candidates the paragraphs actually link; `cover` is the card's URL.
    """
    candidates = [{"slug": r["slug"], "title": r["title"]} for r in event.get("related") or []]
    linked = _linked_slugs(draft["paragraphs"])
    related = [r for r in candidates if r["slug"] in linked]
    title = draft["title"]
    slug = slug or make_slug(title)
    first = sources[0]
    return {
        "slug": slug,
        "title": title,
        "summary": draft["summary"],
        "publishedAt": iso_z(now),
        "eventDate": event["event_date"],
        "category": CATEGORY,
        "contentHtml": to_html(draft["paragraphs"], related=[r["slug"] for r in candidates]),
        "cover16": {"url": cover, "alt": title, "width": CARD_W, "height": CARD_H},
        "cover1": None,
        "source": {"name": first["outlet"], "url": first["url"]},
        "social": dict(draft["social"]),
        "newsSources": [{"url": s["url"], "title": s["title"], "outlet": s["outlet"]} for s in sources],
        "tracking": None,
        "trackingSpec": None,
        "backtrack": None,
        "vesselMmsi": None,
        "track": None,
        "tracks": [],
        "related": related,
        "subjects": _subjects(draft),
    }


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _outlet(lead, final_url: str, site_name: str = "") -> str:
    """The outlet's own name from its page, else the provider's outlet, else the final host."""
    if site_name:
        return site_name
    if lead.outlet and lead.outlet not in WRAPPER_HOSTS:
        return lead.outlet
    return re.sub(r"^www\.", "", _host(final_url))


def _reason(status: int, data: dict) -> str:
    if isinstance(data, dict) and data.get("reason"):
        return f"{status} {data['reason']}"
    if isinstance(data, dict) and isinstance(data.get("errors"), list):
        return f"{status} " + "; ".join(str(e) for e in data["errors"])[:300]
    return f"site returned {status}"


# ---- the run -----------------------------------------------------------------

class Run:
    def __init__(self, client, session, generate, now, dry, out: Path, report: Report):
        self.client, self.session, self.generate = client, session, generate
        self.now, self.dry, self.out, self.report = now, dry, out, report
        self.since = iso_z(now - timedelta(days=INDEX_DAYS))
        self.index: list[dict] = []

    def load_index(self):
        try:
            self.index = self.client.index(self.since)
        except SiteError as e:
            raise Infra(f"site index unreachable: {e}") from None
        print(f"[trends] index: {len(self.index)} stories in the last {INDEX_DAYS} days")

    def gated_leads(self, leads):
        """(lead, LinkResult) for every lead whose page is a live article off a redirect wrapper."""
        with ThreadPoolExecutor(max_workers=CHECK_WORKERS) as pool:
            results = list(pool.map(lambda l: check_url(self.session, l.url, source=True), leads))
        gated, finals = [], set()
        for lead, res in zip(leads, results):
            final = res.final_url or res.url
            if not res.ok or _host(final) in WRAPPER_HOSTS or final in finals:
                continue
            finals.add(final)
            gated.append((lead, res))
        print(f"[trends] leads: {len(leads)} found, {len(gated)} passed the link check")
        return gated

    def related_for(self, sources, follow_up):
        """[{slug, title}] the story may link to (follow-up first, then the newest sharing a subject), with texts."""
        text = " ".join(s.text or "" for s in sources)
        wanted = []
        for row in self.index:
            for s in row.get("subjects") or []:
                if not isinstance(s, dict):
                    continue
                v = str(s.get("value", "")).strip()
                pair = (str(s.get("kind", "")), v)
                if v and "," not in v and pair not in wanted and re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", text, re.I):
                    wanted.append(pair)
        rows = []
        if wanted:
            try:
                rows = self.client.index(self.since, wanted[:SUBJECTS_MAX])
            except SiteError as e:
                print(f"[trends] related lookup failed: {e}")
        by_slug = {r.get("slug"): r for r in self.index}
        ordered = ([by_slug[follow_up]] if follow_up in by_slug else []) + list(rows)
        related, texts = [], {}
        for r in ordered:
            slug, title = r.get("slug"), r.get("title")
            if not slug or not title or slug in texts:
                continue
            try:
                body = self.client.story_text(slug)
            except SiteError as e:
                print(f"[trends] story text for {slug} failed: {e}")
                body = ""
            if not body:
                continue
            related.append({"slug": slug, "title": title})
            texts[slug] = body
            if len(related) >= RELATED_MAX:
                break
        return related, texts

    def event(self, ev, by_url):
        pairs = [by_url[u] for u in ev["lead_urls"] if u in by_url]
        sources = [res for _, res in pairs]
        outlets, news = {}, []
        for lead, res in pairs:
            outlet = _outlet(lead, res.final_url, res.site_name)
            outlets[res.final_url] = outlets[lead.url] = outlet
            news.append({"url": strip_tracking(res.final_url), "title": lead.title, "outlet": outlet})
        label = ev.get("why") or ", ".join(lead.title for lead, _ in pairs)[:120] or "event"

        related, texts = self.related_for(sources, ev.get("follow_up_of"))
        follow_up = ev.get("follow_up_of") if ev.get("follow_up_of") in texts else None
        ev = {**ev, "follow_up_of": follow_up}
        gate = dict(sources=sources, index=self.index, related_texts=texts, event_date=ev["event_date"],
                    now=self.now, lead_dates=[lead.date for lead, _ in pairs])
        draft = self.draft(ev, sources, related, outlets, label)
        if draft is None:
            return
        ev, gate = self.dated(ev, gate, draft)
        if ev is None:
            return
        failures, clean = check_story(draft, **gate)
        if failures and all(f.startswith(LENGTH_FAILURES) for f in failures):
            # One rewrite when the only misses are title/summary lengths; the new draft passes every gate again.
            print(f"[trends] '{draft['title']}' over a length limit; asking the writer once more")
            draft = self.draft(ev, sources, related, outlets, label, retry_note=length_retry_note(failures))
            if draft is None:
                return
            ev, gate = self.dated(ev, gate, draft)
            if ev is None:
                return
            failures, clean = check_story(draft, **gate)
        if failures:
            print(f"[trends] skipped '{draft['title']}': {'; '.join(failures)}")
            self.report.skip(draft["title"], "; ".join(failures))
            return
        title = clean["title"]
        card = render_card(*card_inputs(clean, ev["event_date"]))
        story_ev = {**ev, "related": related}
        story = self.preflight(clean, story_ev, news)
        if story is None:
            return
        slug = story["slug"]
        if self.dry:
            (self.out / f"{slug}.json").write_text(json.dumps(story, ensure_ascii=False, indent=2))
            (self.out / f"{slug}.webp").write_bytes(card)
            self.accept(story, f"{self.client.origin}/trends/{slug}")
            return
        try:
            url = self.client.upload_media(slug, COVER_NAME, card, "image/webp")
        except SiteError as e:
            self.report.fail(title, f"card upload: {e}")
            return
        story = assemble_story(clean, story_ev, news, url, self.now, slug=slug)
        try:
            status, data = self.client.publish(story, dry=False)
        except SiteError as e:
            self.report.fail(title, f"publish after card upload: {e}")
            return
        if status != 201:
            self.report.fail(title, f"publish after card upload: {_reason(status, data)}")
            return
        self.accept(story, f"{self.client.origin}/trends/{slug}")

    def dated(self, ev, gate, draft):
        """The event and gate inputs re-dated to the writer's event date (read from the full sources; the
        selection only saw lead snippets). (None, None) after reporting the skip when that date is stale."""
        when = draft["event_date"]
        if when != ev["event_date"]:
            print(f"[trends] event date {ev['event_date']} -> {when} (from the writer)")
        if stale_event(when, self.now):
            print(f"[trends] skipped '{draft['title']}': stale event ({when})")
            self.report.skip(draft["title"], f"stale event ({when})")
            return None, None
        return {**ev, "event_date": when}, {**gate, "event_date": when}

    def draft(self, ev, sources, related, outlets, label, retry_note=None):
        """The writer's draft, or None after reporting the skip (bad shape or an unusable Claude reply)."""
        try:
            return write(ev, sources, related, generate=self.generate, outlets=outlets, retry_note=retry_note)
        except ValueError as e:
            self.report.skip(label, f"writer: {e}")
        except ClaudeError as e:
            if not e.reason.startswith(MALFORMED_REPLY):
                raise
            print(f"[trends] skipped '{label}': Claude reply unusable ({e.reason})")
            self.report.skip(label, f"writer: Claude reply unusable ({e.reason})")
        return None

    def preflight(self, clean, story_ev, news):
        """Dry publish to settle the slug (one -<eventDate> retry) before any upload, so a live card
        upload never lands on another story's slug. Returns the story, or None when skipped."""
        slugs = (make_slug(clean["title"]), retry_slug(clean["title"], story_ev["event_date"]))
        for attempt, slug in enumerate(slugs):
            story = assemble_story(clean, story_ev, news, cover_url(slug), self.now, slug=slug)
            try:
                status, data = self.client.publish(story, dry=True)
            except SiteError as e:
                self.report.fail(clean["title"], f"publish check: {e}")
                return None
            if status == 200:
                return story
            if status == 409 and isinstance(data, dict) and data.get("reason") == "duplicate-slug" and attempt == 0:
                continue
            print(f"[trends] skipped '{clean['title']}': {_reason(status, data)}")
            self.report.skip(clean["title"], _reason(status, data))
            return None
        return None

    def accept(self, story, url):
        print(f"[trends] {'would publish' if self.dry else 'published'} {story['slug']}")
        self.report.publish(story["title"], url, [(n["outlet"], n["url"]) for n in story["newsSources"]])
        self.index.append({"slug": story["slug"], "title": story["title"], "publishedAt": story["publishedAt"],
                           "eventDate": story["eventDate"], "subjects": story["subjects"],
                           "sourceUrls": [n["url"] for n in story["newsSources"]]})


def _run(args, env, session, generate, now, report: Report, max_stories: int) -> None:
    secret = env.get("TRENDS_PUBLISH_SECRET") or ""
    if not secret:
        raise Infra("TRENDS_PUBLISH_SECRET is not set")
    origin = env.get("MARINERADAR_SITE_ORIGIN") or SITE_DEFAULT
    out = Path(args.out)
    run = Run(SiteClient(session, origin, secret), session, generate, now, report.dry, out, report)
    run.load_index()

    topics = json.loads(Path(args.topics).read_text())
    keys = {"gemini": env.get("GEMINI_API_KEY") or "", "openai": env.get("OPEN_AI_KEY") or "",
            "scrapecreators": env.get("SCRAPECREATORS_API_KEY") or ""}
    leads, failed = find_news(session, topics, now, keys)
    report.providers_failed = list(failed)
    if not leads and {f.split(":", 1)[0] for f in failed} >= {name for name, _ in PROVIDERS}:
        raise Infra("every news provider failed")

    gated = run.gated_leads(leads)
    if len(gated) < 2:
        return
    by_url = {lead.url: (lead, res) for lead, res in gated}
    try:
        events = select([lead for lead, _ in gated], run.index, max_stories, generate=generate)
    except ValueError as e:
        report.skip("event selection", f"malformed model output: {e}")
        return
    print(f"[trends] {len(events)} events selected")
    for ev in events:
        if stale_event(ev["event_date"], now):
            print(f"[trends] skip: stale event ({ev['event_date']})")
            report.skip(ev.get("why") or "event", f"stale event ({ev['event_date']})")
            continue
        try:
            run.event(ev, by_url)
        except (ClaudeError, Infra):
            raise
        except Exception as e:  # one broken story must not stop the others; frames only, never the message
            print(f"[trends] internal error: {type(e).__name__}\n" + "".join(traceback.format_tb(e.__traceback__)))
            report.fail(ev.get("why") or "event", f"internal error: {type(e).__name__}")


def _deliver(report: Report, env, send) -> None:
    token, chat = env.get("TELEGRAM_BOT_TOKEN") or "", env.get("TELEGRAM_CHAT_ID") or ""
    if not token or not chat:
        print("[trends] Telegram is not configured; report not sent")
        return
    try:
        send(token, chat, report.render(), parse_mode="HTML")
    except Exception as e:  # the report must never change the exit code
        print(f"[trends] Telegram report failed: {type(e).__name__}")


def main(argv=None, *, session=None, generate=None, send=None, now=None, environ=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--live", action="store_true", help="publish for real (default: dry run)")
    p.add_argument("--dry-run", action="store_true", help="force a dry run (wins over --live)")
    p.add_argument("--max-stories", default="4", help="a positive integer (default 4)")
    p.add_argument("--out", default="out")
    p.add_argument("--topics", default=str(TOPICS))
    args = p.parse_args(argv)
    env = os.environ if environ is None else environ
    now = now or datetime.now(timezone.utc)
    dry = args.dry_run or not args.live
    Path(args.out).mkdir(parents=True, exist_ok=True)
    report = Report(dry=dry)
    max_stories = positive_int(args.max_stories)
    if max_stories is None:
        report.fatal = "--max-stories must be a positive integer"
        print(f"[trends] run failed: {report.fatal}")
        _deliver(report, env, send or telegram_send)
        return 2
    print(f"[trends] {'DRY RUN' if dry else 'LIVE'} run, at most {max_stories} stories")
    code = 0
    try:
        _run(args, env, session or requests.Session(), generate or claude_api.generate_json, now, report, max_stories)
    except Infra as e:
        report.fatal, code = str(e), 1
    except ClaudeError as e:
        report.fatal, code = f"Claude unavailable ({e.reason})", 1
    except Exception as e:  # never print the message: it may hold a URL
        report.fatal, code = f"internal error: {type(e).__name__}", 1
    if code:
        print(f"[trends] run failed: {report.fatal}")
    _deliver(report, env, send or telegram_send)
    return code


if __name__ == "__main__":
    sys.exit(main())
