"""Trends pipeline: find maritime news, have Claude write Trends stories, gate them, render a card, publish.

Dry unless --live: a dry run uploads no media, calls the publish endpoint with ?dry=1 and writes each
story's JSON and card to --out for the sealed preview. Exit 1 only for infrastructure failures (site or
desk unreachable, spend ledger unavailable or at its cap) and 2 for a --max-stories that is not a
positive integer. Live --alert-on-stall runs exit 3 once per 24-hour publication gap.
A Claude failure or unusable reply for one event skips that event; a grouping failure
skips grouping for the run; a daily Claude limit pauses that work until the next UTC day. Each is reported
and the run continues.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

from tr_budget import ClaudeError, BudgetError, Budget, MeteredSession, ClaudeClient, DailyLimitError
from notify import telegram_send
from tr_card import fold, render_card
from tr_gates import check_confirmation_sources, check_story, stale_event
from tr_links import WRAPPER_HOSTS, check_url
from tr_news import find_news, strip_tracking
from tr_report import Report, measures, publication_health, summary_due
from tr_desk import DeskClient, DeskValueTooLarge
from tr_events import (group_events, lead_excerpt, agreement, NoSupportingEvidence, publication_rule, persist_event, source_snapshot,
                       recheck_sources, queue_correction, resume_pending, PublicationDeferred)
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from tr_site import SiteClient, SiteError
from tr_writer import LINK, SITE_TREND, check_draft, to_html, write
from tr_claim_log import log_rejection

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
CHECK_WORKERS = 8
CARD_W, CARD_H = 1280, 720
# Claude replies that are unusable for this one story. Any ClaudeError skips only the event it was for.
# Dry-publish statuses that judge the story itself: validation 400, duplicate slug/source 409, unknown
# correctedBy 422. Other statuses (401, 403, 408, 429, ...) are not verdicts on the event.
SITE_GATE_STATUSES = (400, 409, 422)
# Failed Claude attempts (unusable reply, refusal, HTTP or token-count error) allowed on one judged
# source set before the event is parked like a gate rejection.
CLAUDE_ATTEMPTS = 3
MALFORMED_REPLY = ("invalid-json", "incomplete-response", "empty-response", "refusal")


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


def date_label(event_date: str | None) -> str:
    if event_date is None:
        return "Maritime news"
    d = date.fromisoformat(event_date)
    return f"{d.day} {d.strftime('%b %Y')}"


def card_inputs(draft: dict, event_date: str | None) -> tuple[str, str, str]:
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
        "eventId": event["event_id"],
        "status": event.get("status", "confirmed"),
        "disputed": event.get("disputed", False),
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
    def __init__(self, client, session, generate, now, dry, out: Path, report: Report, max_stories=6):
        self.client, self.session, self.generate = client, session, generate
        self.now, self.dry, self.out, self.report = now, dry, out, report
        self.max_stories = min(max_stories, 6)
        self.since = iso_z(now - timedelta(days=INDEX_DAYS))
        self.index: list[dict] = []
        self.desk = None
        self.events = {}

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
        from tr_feeds import is_official_url, timestamp
        feed_config = json.loads((ROOT / "data/trends_feeds.json").read_text())
        gated, finals = [], set()
        for lead, res in zip(leads, results):
            final = res.final_url or res.url
            if not res.ok or _host(final) in WRAPPER_HOSTS or final in finals:
                continue
            finals.add(final)
            lead.summary = lead_excerpt(res.text)
            lead.source_hash = hashlib.sha256(res.text.encode()).hexdigest()
            lead.official = is_official_url(final, feed_config)
            lead.first_seen = getattr(lead, "first_seen", None) or iso_z(self.now)
            lead.published_at = getattr(lead, "published_at", None) or res.published
            candidates = [v for v in (getattr(lead, "development_date", None), getattr(lead, "date", None),
                                      res.modified) if timestamp(v)]
            if candidates:
                lead.development_date = max(candidates, key=timestamp)[:10]
            if timestamp(res.modified) and (not timestamp(getattr(lead, 'updated', None)) or
                                             timestamp(res.modified) > timestamp(lead.updated)):
                lead.updated = res.modified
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
        self.rejection = None  # set when a gate (not a transport or site failure) rejects the event
        self.claude_failure = None  # set when the writer or claim check got no usable Claude reply
        pairs = [by_url[u] for u in ev["lead_urls"] if u in by_url][:6]
        sources = [res for _, res in pairs]
        outlets, news = {}, []
        for lead, res in pairs:
            outlet = _outlet(lead, res.final_url, res.site_name)
            outlets[res.final_url] = outlets[lead.url] = outlet
            news.append({"url": strip_tracking(res.final_url), "title": lead.title, "outlet": outlet})
        label = ev.get("why") or ", ".join(lead.title for lead, _ in pairs)[:120] or "event"

        related, texts = self.related_for(sources, ev.get("follow_up_of"))
        follow_up = ev.get("follow_up_of") if ev.get("follow_up_of") in texts else None
        # Keep fetched pages local to this draft and its rewrite; never persist them as current sources.
        ev = {**ev, "follow_up_of": follow_up, "related_texts": texts}
        verdict = ev.get("agreement_verdict", {})
        gate = dict(sources=sources, index=self.index, related_texts=texts, event_date=ev["event_date"],
                    now=self.now, lead_dates=[lead.date for lead, _ in pairs],
                    event_id=ev["event_id"], development_date=ev.get("development_date"),
                    status=ev.get("status", "confirmed"), official_urls=ev.get("official_urls", []),
                    agreement_verdict=verdict, earlier_sources=ev.get("earlier_sources", []),
                    new_development=ev.get("new_development"))
        self.write_attempts = 0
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
            self.rejection = "; ".join(failures)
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
            return story
        if self.desk and (ev.get("disputed") or ev.get("correction")) and follow_up:
            queue_correction(self.desk, ev, story, follow_up, self.now)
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
        if not data.get("publishedAt"):
            self.report.fail(title, "publish response missing server publishedAt")
            return
        story["publishedAt"] = data["publishedAt"]
        self.accept(story, f"{self.client.origin}/trends/{slug}")
        if self.desk and (ev.get("disputed") or ev.get("correction")) and follow_up:
            resume_pending(self.desk, self.index, self.publish_pending, self.client.patch, self.now,
                           alert=self.report.notices.append)
        return story

    def publish_pending(self, story):
        # Re-render from the stored complete payload: a crash before media upload is recoverable.
        if self.dry:
            return {"slug": story["slug"]}
        if len(self.report.published) >= self.max_stories or daily_count(self.index, self.now) >= 20:
            raise PublicationDeferred("story ceiling; leave correction queued")
        card = render_card(*card_inputs(story, story["eventDate"]))
        status, response = self.client.publish(story, dry=True)
        if status != 200:
            raise SiteError("pending preflight refused", status)
        self.client.upload_media(story["slug"], COVER_NAME, card, "image/webp")
        status, response = self.client.publish(story, dry=False)
        if status != 201 or not response.get("publishedAt"):
            raise SiteError("pending publish not confirmed", status)
        story = {**story, "publishedAt": response["publishedAt"]}
        self.accept(story, self.client.origin + "/trends/" + story["slug"])
        return response

    def dated(self, ev, gate, draft):
        """The event and gate inputs re-dated to the writer's event date (read from the full sources; the
        selection only saw lead snippets). (None, None) after reporting the skip when that date is stale."""
        when = draft["event_date"]
        if ev.get("follow_up_of") and ev["event_date"] is not None and when != ev["event_date"]:
            self.report.skip(draft["title"], "writer changed retained incident date")
            self.rejection = "writer changed retained incident date"
            return None, None
        if when != ev["event_date"]:
            print(f"[trends] event date {ev['event_date']} -> {when} (from the writer)")
        development = ev.get("development_date", when)
        if stale_event(development, self.now) or (when is not None and when > development):
            self.rejection = f"stale development or invalid incident order ({development})"
            print(f"[trends] skipped '{draft['title']}': {self.rejection}")
            self.report.skip(draft["title"], self.rejection)
            return None, None
        return {**ev, "event_date": when}, {**gate, "event_date": when, "development_date": development}

    def draft(self, ev, sources, related, outlets, label, retry_note=None, feedback=None, previous_draft=None):
        """The writer's draft, or None after reporting the skip (bad shape or an unusable Claude reply)."""
        if getattr(self, "write_attempts", 0) >= 2:
            self.report.skip(label, "writer retry limit")
            self.rejection = "writer retry limit"
            return None
        self.write_attempts = getattr(self, "write_attempts", 0) + 1
        stage = 'writer'
        try:
            draft = write(ev, sources, related, generate=self.generate, outlets=outlets, retry_note=retry_note,
                          feedback=feedback, previous_draft=previous_draft,
                          agreement_verdict=ev.get("agreement_verdict"), published_claims=ev.get("published_claims"))
            links = _linked_slugs(draft['paragraphs'])
            linked = [r for r in related if r['slug'] in links and r['slug'] in ev['related_texts']]
            # Bound the total history separately. Never follow a URL supplied by the model.
            limit = min(6000, 12000 // max(1, len(linked)))
            history = [{**r, 'text': ev['related_texts'][r['slug']][:limit]} for r in linked]
            stage = 'verifier'
            verdict = check_draft(draft, sources, ev.get('agreement_verdict', {}), generate=self.generate,
                                  outlets=outlets, history=history, development_date=ev.get('development_date'))
            if not verdict["supported"]:
                log_rejection(draft, sources, verdict, self.write_attempts)
                if retry_note:
                    self.report.skip(label, "draft has unsupported claims after rewrite")
                    self.rejection = "draft has unsupported claims after rewrite"
                    return None
                return self.draft(ev, sources, related, outlets, label, previous_draft=draft,
                                  feedback=verdict.get('unsupported'),
                                  retry_note="The factual claim check failed. Use only supported source claims and their attributions.")
            return draft
        except ValueError as e:
            self.claude_failure = f"{stage}: {e}"
        except DailyLimitError:
            raise
        except ClaudeError as e:
            what = "Claude reply unusable" if e.reason.startswith(MALFORMED_REPLY) else "Claude error"
            print(f"[trends] skipped '{label}': {what} ({e.reason})")
            self.claude_failure = f"{stage}: {what} ({e.reason})"
        self.report.fail(label, self.claude_failure)
        return None

    def preflight(self, clean, story_ev, news):
        """Dry publish to settle the slug before any upload, so a live card never overwrites another story's."""
        suffix_day = story_ev["event_date"] or story_ev["development_date"]
        slugs = (make_slug(clean["title"]), retry_slug(clean["title"], suffix_day))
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
            if status in SITE_GATE_STATUSES:  # the site's own gates; auth, rate limits and 5xx stay queued
                self.rejection = _reason(status, data)
            return None
        return None

    def accept(self, story, url):
        print(f"[trends] {'would publish' if self.dry else 'published'} {story['slug']}")
        self.report.publish(story["title"], url, [(n["outlet"], n["url"]) for n in story["newsSources"]])
        self.index.append({"slug": story["slug"], "title": story["title"], "publishedAt": story.get("publishedAt"), "previewAt": iso_z(self.now) if self.dry else None,
                           "eventId": story["eventId"], "status": story["status"], "disputed": story["disputed"],
                           "eventDate": story["eventDate"], "subjects": story["subjects"],
                           "sourceUrls": [n["url"] for n in story["newsSources"]]})


def daily_count(index, now):
    return sum(str(row.get("publishedAt") or row.get("previewAt") or "")[:10] == now.date().isoformat() for row in index)


def _lead_seen_version(lead):
    from tr_feeds import timestamp
    key = (getattr(lead, 'seen_key', None) or getattr(lead, 'item_id', None) or
           getattr(lead, 'id', None) or lead.url)
    dates = [timestamp(getattr(lead, field, None)) for field in ('updated', 'published_at', 'date', 'development_date')]
    newest = max((value for value in dates if value), default=None)
    return key, iso_z(newest) if newest else None


def _processed_version(desk, lead, unfinished_events=()):
    from tr_feeds import timestamp
    key, version = _lead_seen_version(lead)
    seen = desk.get('seen', key, {})
    if not seen:
        return False
    # Seen is written before publication. Unfinished event work must survive that write.
    if not seen.get('reason'):
        for event in unfinished_events:
            event_urls = set(event.get('lead_urls', [])) | {row.get('url') for row in event.get('pending_leads', [])}
            if seen.get('event_id') == event.get('event_id') or lead.url in event_urls:
                return False
    if timestamp(version) and (not timestamp(seen.get('updated')) or timestamp(version) > timestamp(seen['updated'])):
        return False
    source_hash = getattr(lead, 'source_hash', None)
    if source_hash and seen.get('source_hash'):
        return source_hash == seen['source_hash']
    return bool(timestamp(version) and timestamp(seen.get('updated')) and
                timestamp(version) <= timestamp(seen['updated']))


def _needs_work(event):
    """Unpublished or queued work. A rejected event waits for a genuinely new lead or source version."""
    if event.get("rejected"):
        return False
    return not event.get("published_slug") or event.get("needs_publish") or event.get("pending_leads")


def _judged(pairs):
    """{url: page hash} of the lead/source set an event was judged on."""
    return {lead.url: getattr(lead, "source_hash", None) or getattr(result, "source_hash", None)
            for lead, result in pairs}


def _mark_seen_rejected(desk, ev, leads, reason, now):
    """Seen rows with a reason: the same lead versions do not re-enter grouping."""
    expires = iso_z(now + timedelta(days=7))
    for lead in leads:
        key, version = _lead_seen_version(lead)
        desk.put("seen", key, {"updated": version, "first_seen": getattr(lead, "first_seen", None) or iso_z(now),
                               "event_id": ev["event_id"], "reason": reason,
                               "source_hash": getattr(lead, "source_hash", None)}, expires_at=expires)


def _reject(desk, report, ev, reason, judged, leads, now, *, skip=True):
    """Record why the event was not published and what it was judged on, and stop replaying it. It
    re-opens only when a lead or source not in `judged` (or with a changed page) arrives."""
    if skip:
        report.skip(ev.get("title", "event"), reason)
    ev.pop("claude_attempts", None)
    ev.update(needs_publish=False, pending_leads=[],
              rejected={"reason": reason[:300], "at": iso_z(now), "judged": judged})
    desk.put("event", ev["event_id"], {k: v for k, v in ev.items() if k != "earlier_sources"},
             expires_at=iso_z(now + timedelta(days=7)))
    _mark_seen_rejected(desk, ev, leads, reason[:300], now)


def _claude_failed(desk, report, ev, reason, judged, leads, now):
    """Count a failed Claude attempt on this judged source set (a new set restarts the count). After
    CLAUDE_ATTEMPTS the event is parked like a gate rejection, so it re-opens only on a new lead or page."""
    attempts = ev.get("claude_attempts") or {}
    if attempts.get("judged") != judged:
        attempts = {"count": 0, "judged": judged}
    attempts.update(count=attempts["count"] + 1, reason=reason[:300])
    if attempts["count"] >= CLAUDE_ATTEMPTS:
        ev.pop("claude_attempts", None)
        _reject(desk, report, ev, f"claude: {reason}", judged, leads, now, skip=False)
        return
    ev["claude_attempts"] = attempts
    desk.put("event", ev["event_id"], {k: v for k, v in ev.items() if k != "earlier_sources"},
             expires_at=iso_z(now + timedelta(days=7)))


def _remember_rejections(desk, rejected, now):
    for row in rejected:
        lead = row['lead']
        key, version = _lead_seen_version(lead)
        desk.put('seen', key, {'updated': version, 'first_seen': getattr(lead, 'first_seen', None) or iso_z(now),
                              'reason': row['reason'], 'source_hash': getattr(lead, 'source_hash', None)}, expires_at=iso_z(now + timedelta(days=7)))


GROUPING_EXAMPLES = 10  # rejected lead titles listed per run, so the log shows what discovery brought in


def _grouping_summary(gated, events, rejected) -> list[str]:
    """Report lines saying what grouping made of this run's leads."""
    strong = sum(1 for ev in events if ev["importance"] >= 3)
    lines = [f"Grouping: {len(gated)} leads, {len(events)} events ({strong} at importance 3+)."]
    reasons = {}
    for row in rejected:
        lead = row["lead"]
        title = lead.get("title") if isinstance(lead, dict) else getattr(lead, "title", "")
        reasons.setdefault(row["reason"], []).append(str(title or "untitled")[:120])
    for reason, titles in reasons.items():
        shown = "; ".join(titles[:GROUPING_EXAMPLES])
        more = f" (+{len(titles) - GROUPING_EXAMPLES} more)" if len(titles) > GROUPING_EXAMPLES else ""
        lines.append(f"{len(titles)} leads rejected, {reason}: {shown}{more}")
    return lines


def _why(error) -> str:
    """A short, URL-free reason for a skipped Claude step."""
    if isinstance(error, ClaudeError):
        return error.reason[:120]
    return f"{type(error).__name__}: {str(error)[:120]}"


def daily_limit_reached(desk, report, task, now):
    """A task's daily Claude calls are used up: that work stops quietly until the next UTC day, with one
    report notice per task per day."""
    day = now.astimezone(timezone.utc).date().isoformat()
    report.limited = True
    key = f"daily:{day}:{task}"
    if not desk.get("alerts", key):
        report.notices.append(f"Daily Claude limit reached for {task}; that work resumes after 00:00 UTC.")
        desk.put("alerts", key, True, expires_at=iso_z(now + timedelta(days=2)))


def discover_leads(session, desk, topics, keys, now, env, index, generate, report):
    from tr_feeds import discover as feeds
    from tr_signals import discover as signals
    from tr_news import sweep_topics, targeted_search, worth_searching
    from tr_social import discover as social
    from tr_topics import active_topics, expand
    from tr_budget import SOCIAL_INTERVAL_HOURS
    feed_config = json.loads((ROOT / "data/trends_feeds.json").read_text())
    chokepoints = json.loads((ROOT / "data/trends_chokepoints.json").read_text())
    leads = feeds(session, feed_config, desk, now, on_failure=report.notices.append)
    # A tips-only feed (Google News) links to wrapper pages the link check can never resolve, so its
    # items are not leads: their headlines only seed paid follow-up searches, which find the outlet.
    tips = [l["title"] for l in leads if l.get("tip")]
    leads = [l for l in leads if not l.get("tip")]
    from tr_benchmark import record_benchmarks
    record_benchmarks(desk, leads, now, generate, on_failure=report.notices.append,
                      on_daily_limit=lambda task: daily_limit_reached(desk, report, task, now))
    open_rows = desk.list("event")
    # Success timestamps schedule normal work; attempt timestamps also bound failed paid work.
    topics = active_topics(topics, desk)
    if desk.due("expansion", 24, now) and desk.due("attempt:expansion", 24, now):
        desk.mark_success("attempt:expansion", now, 24)
        try:
            expand(desk, [r["value"] for r in open_rows], index, now, generate=generate)
            desk.mark_success("expansion", now, 24)
            topics = active_topics(topics, desk)
        except DailyLimitError as error:
            daily_limit_reached(desk, report, error.task, now)
        except (ClaudeError, ValueError) as error:
            # The attempt time is already saved, so a failing expansion is not retried for a day.
            report.notices.append(f"Topic expansion skipped ({_why(error)}).")
    if desk.due("sweep", 6, now) and desk.due("attempt:sweep", 6, now):
        # Rotate topics by the scheduled slot, so an early (within tolerance) sweep still moves on.
        slot = desk.mark_success("attempt:sweep", now, 6)
        found, failed = find_news(session, sweep_topics(topics, slot), now, keys)
        leads.extend(vars(l) for l in found)
        report.providers_failed.extend(failed)
        if not failed:
            desk.mark_success("sweep", now, 6)
    signal_vars = ("INGEST_QUERY_SECRET", "SHIP_API_KEY", "SHIP_API_ORIGIN")
    missing_signals = [key for key in signal_vars if not (env.get(key) or "").strip()]
    queries = []
    if missing_signals:
        report.notices.append("Signals skipped: missing " + ", ".join(missing_signals) + ".")
    else:
        queries = signals(session, desk, chokepoints, now,
                          ingest_secret=env["INGEST_QUERY_SECRET"],
                          ship_api_key=env["SHIP_API_KEY"],
                          ingest_endpoint=env.get("INGEST_QUERY_ENDPOINT", "https://ingest.lascade.com/query"),
                          ship_api_origin=env["SHIP_API_ORIGIN"], on_notice=report.notices.append)

    if desk.due("social", SOCIAL_INTERVAL_HOURS, now) and desk.due("attempt:social", SOCIAL_INTERVAL_HOURS, now):
        slot = desk.mark_success("attempt:social", now, SOCIAL_INTERVAL_HOURS)
        social_queries, failed = social(session, topics, now, keys.get("scrapecreators", ""), slot=slot)
        queries.extend(social_queries)
        report.providers_failed.extend(failed)
        if not failed:
            desk.mark_success("social", now, SOCIAL_INTERVAL_HOURS)
    targeted = [q["query"] if isinstance(q, dict) else q for q in queries]
    targeted += [e["value"].get("title", "") for e in open_rows
                 if e["value"].get("status") == "developing"]
    # Discovered headlines are follow-up queries only when they read like a maritime incident; the
    # general sweep also returns sport, markets and local news that share words like "port".
    targeted += [l.get("title", "") for l in leads if not l.get("official") and worth_searching(l.get("title", ""))]
    targeted += [t for t in tips if worth_searching(t)]
    if tips:
        report.notices.append(f"Tips: {len(tips)} headlines from tips-only feeds, "
                              f"{sum(1 for t in tips if worth_searching(t))} queued for follow-up search.")
    found, failed = targeted_search(session, targeted, now, keys, desk, active=True)
    leads.extend(vars(l) for l in found)
    report.providers_failed.extend(failed)
    out = []
    for lead in leads:
        lead.setdefault("date", (lead.get("updated") or lead.get("published_at") or now.date().isoformat())[:10])
        lead.setdefault("first_seen", iso_z(now))
        lead.setdefault("topic", "")
        out.append(SimpleNamespace(**lead))
    return out


def retry_checks(generate):
    """One metered retry for malformed checks, never a refusal, transport error or extra writer call."""
    def checked(prompt, **kwargs):
        try:
            return generate(prompt, **kwargs)
        except ClaudeError as exc:
            # Draft verification owns one shared retry for malformed JSON and invalid decisions.
            if (kwargs.get('task') not in ('grouping', 'agreement') or
                    exc.reason not in ('invalid-json', 'empty-response', 'incomplete-response:max_tokens')):
                raise
            retry = '\nReturn concise JSON only. No markdown or explanation.'
            if kwargs.get('task') == 'agreement':
                retry += (' Keep all source IDs, origins and evidence references. Use short phrases for '
                          'material conflicts and one sentence for claims. Do not quote passages.')
            return generate(prompt + retry, **kwargs)
    return checked


def _run(args, env, session, generate, now, report: Report, max_stories: int, budget_clock=None) -> None:
    secret = env.get("TRENDS_PUBLISH_SECRET") or ""
    if not secret:
        raise Infra("TRENDS_PUBLISH_SECRET is not set")
    origin = env.get("MARINERADAR_SITE_ORIGIN") or SITE_DEFAULT
    site = SiteClient(session, origin, secret)
    desk = DeskClient(site, dry=report.dry)
    budget = Budget(site, now, clock=budget_clock)
    rate = env.get("SCRAPECREATORS_CREDIT_MICROS", "")
    metered = MeteredSession(session, budget, scrape_credit_micros=(positive_int(rate) or 0) if rate else None)
    generate = retry_checks(generate or ClaudeClient(metered, env.get("CLAUDE_API_KEY", ""), desk=desk).generate_json)
    run = Run(site, metered, generate, now, report.dry, Path(args.out), report, max_stories=max_stories)
    run.desk = desk
    run.load_index()
    resume_pending(desk, run.index, run.publish_pending, site.patch, now, alert=report.notices.append)
    topics = json.loads(Path(args.topics).read_text())
    keys = {"gemini": env.get("GEMINI_API_KEY") or "", "scrapecreators": env.get("SCRAPECREATORS_API_KEY") or ""}
    open_events = []
    rechecked = []
    for row in desk.list("event"):
        event, changed = recheck_sources(row["value"], lambda u: check_url(metered, u, source=True), now)
        try:
            desk.put("event", row["key"], event, expires_at=row.get("expiresAt"))
        except DeskValueTooLarge:
            report.skip(event.get("title", "event"), "desk state too large to save")
            continue
        open_events.append(event)
        rechecked.extend(changed)
    try:
        leads = discover_leads(metered, desk, topics, keys, now, env, run.index, generate, report) + rechecked
        # Unpublished events survive provider outages and process death after the seen write.
        for ev in open_events:
            if _needs_work(ev) and (not ev.get("published_slug") or ev.get("needs_publish")):
                leads.extend(SimpleNamespace(**l) for l in ev.get("leads", []))
        unique = {l.url: l for l in leads}
        leads = list(unique.values())[:150]
        unfinished = [event for event in open_events if _needs_work(event)]
        gated = [(lead, result) for lead, result in run.gated_leads(leads)
                 if not _processed_version(desk, lead, unfinished)]
        by_url = {lead.url: (lead, res) for lead, res in gated}
        rejected = []
        grouped = False
        try:
            events = group_events([l for l, _ in gated], run.index, open_events, generate=generate, now=now,
                                  rejected=rejected)
            grouped = True
        except DailyLimitError as error:
            # Ungrouped leads are not marked seen; they are grouped once the limit resets.
            daily_limit_reached(desk, report, error.task, now)
            events = []
        except (ClaudeError, ValueError) as error:
            # Unusable grouping: the leads stay unseen and are grouped again next run.
            report.fail('Grouping skipped this run', _why(error))
            events = []
        _remember_rejections(desk, rejected, now)
        if grouped and gated:
            report.notices.extend(_grouping_summary(gated, events, rejected))
        paused = False  # a daily Claude limit for per-event work was reached this run
        for ev in events:
            try:
                # Recovery owns the stored payload until publication and correction linking finish.
                # Re-check here because an earlier event in this run may have queued a job.
                if any(row['value']['event_id'] == ev['event_id'] for row in desk.list('pending')):
                    continue
                if ev['importance'] < 3:
                    report.skip(ev.get("title", "event"), f"importance {ev['importance']}, needs 3+")
                    continue
                # Index identities survive desk expiry; re-fetch prior URLs as retained incident evidence.
                if not ev.get("sources"):
                    ev["sources"] = []
                    for url in ev.get("prior_source_urls", [])[:6]:
                        retained_source = check_url(metered, url, source=True)
                        if retained_source.ok:
                            ev["sources"].append(source_snapshot(retained_source, retained_source.site_name, now))
                # Reuse retained verified source evidence when the new lead is a second source.
                for old in ev.get("sources", []):
                    if old["url"] not in by_url:
                        lead = SimpleNamespace(url=old["url"], title=ev.get("title", ""), outlet=old.get("outlet", ""),
                                               date=old.get("modified") or old.get("published"))
                        result = check_url(metered, lead.url, source=True)
                        if result.ok:
                            by_url[lead.url] = (lead, result)
                event_leads = [l for l, _ in gated if l.url in ev["lead_urls"]]
                if ev.get("rejected"):
                    # Re-open only for a lead/source the rejection was not judged on, or a changed page.
                    judged = ev["rejected"].get("judged") or {}
                    fresh = [l for l in event_leads if l.url in ev["new_lead_urls"] and
                             (l.url not in judged or judged[l.url] != getattr(l, "source_hash", None))]
                    if not fresh:
                        _mark_seen_rejected(desk, ev, [l for l in event_leads if l.url in ev["new_lead_urls"]],
                                            ev["rejected"]["reason"], now)
                        continue
                    ev.pop("rejected")
                ev["needs_publish"] = True
                ev["leads"] = [vars(l) for l in event_leads]
                ev["earlier_sources"] = [v for src in ev.get("sources", []) for v in [src, *src.get("versions", [])]]
                for lead, result in gated:
                    if lead.url not in ev["new_lead_urls"]:
                        continue
                    benchmark = _host(lead.url).removeprefix("www.") in (
                        "ukmto.org", "icc-ccs.org", "gcaptain.com", "splash247.com")
                    from tr_report import _timestamp
                    previous_measure = desk.get("benchmark", lead.url, {})
                    dates = [v for v in (previous_measure.get("published_at"),
                             getattr(lead, "published_at", None)) if _timestamp(v)]
                    first_report = min(dates, key=_timestamp) if dates else None
                    desk.put("benchmark", lead.url, {**previous_measure, "event_id":ev["event_id"],
                             "benchmark":previous_measure.get("benchmark", benchmark),
                             "importance":previous_measure.get("importance", ev["importance"]), "published_at":first_report},
                             expires_at=iso_z(now+timedelta(days=7)))
                # JSON desk snapshots contain only data, never LinkResult instances.
                saved = {k:v for k,v in ev.items() if k != "earlier_sources"}
                persist_event(desk, saved, leads, now)
                pairs = [by_url[u] for u in ev["lead_urls"] if u in by_url][:6]
                if stale_event(ev["development_date"], now):
                    _reject(desk, report, ev, "stale development", _judged(pairs), event_leads, now)
                    continue
                if paused:
                    continue  # persisted and still queued; it is processed once the limit resets
                sources = [r for _, r in pairs]
                for lead, result in pairs:
                    result.outlet = _outlet(lead, result.final_url, result.site_name)
                    if getattr(lead, "provider", "") == "recheck":
                        result.development_date = lead.development_date
                # Keep current labels and historical versions for the agreement prompt.
                retained = {src["url"]:src for src in ev.get("sources", [])}
                ev["sources"] = [{**source_snapshot(r, r.outlet, now),
                                  "versions":retained.get(r.final_url or r.url, {}).get("versions", [])} for r in sources]
                prior = next((r for r in run.index if r.get("slug") == ev.get("follow_up_of")), None)
                if prior and (ev.get("index_reconciled") or not any(e.get("event_id") == ev["event_id"] and e.get("published_claims") for e in open_events)):
                    ev["published_claims"] = site.story_text(prior["slug"]) or ev.get("published_claims", "")
                from tr_feeds import is_official_url
                authorities = json.loads((ROOT / "data/trends_feeds.json").read_text())
                ev["official_urls"] = [u for r in sources if is_official_url(r.final_url or r.url, authorities)
                                       for u in (r.url, r.final_url) if u]
                try:
                    verdict = agreement(ev, sources, generate=generate)
                except NoSupportingEvidence as error:
                    _reject(desk, report, ev, str(error), _judged(pairs), event_leads, now)
                    continue
                except DailyLimitError as error:
                    daily_limit_reached(desk, report, error.task, now)
                    paused = True
                    continue
                except (ClaudeError, ValueError) as error:
                    # The event stays queued and is checked again next run, up to CLAUDE_ATTEMPTS times.
                    report.fail(ev.get("title", "event"), f"agreement: {_why(error)}")
                    _claude_failed(desk, report, ev, f"agreement: {_why(error)}", _judged(pairs), event_leads, now)
                    continue
                ev["agreement_verdict"] = verdict
                prior = next((r for r in run.index if r.get("slug") == ev.get("follow_up_of")), None)
                # A disagreement changes the published story only through its correcting follow-up: Run.event
                # queues that follow-up after every gate, and recovery PATCHes disputed + correctedBy together
                # once it is published. A disagreement that publishes nothing changes nothing.
                status = publication_rule(ev, sources, verdict)
                if status is None:
                    reason = ("publication rule: conflicting reports need two sources or a same-source correction"
                              if not verdict["agrees"] else "publication rule: no publishable sources")
                    _reject(desk, report, ev, reason, _judged(pairs), event_leads, now)
                    continue
                ev["status"] = status
                ev["correction"] = not verdict["agrees"] and verdict.get("same_source_correction", False)
                ev["disputed"] = not verdict["agrees"] and len(sources) >= 2
                if prior and verdict["agrees"] and status == "confirmed" and prior.get("status") == "developing":
                    # Upgrade in place only after the sources pass the source gate (agreement already agrees).
                    blocked = check_confirmation_sources(
                        sources, index=run.index, event_id=ev["event_id"],
                        development_date=ev.get("development_date") or ev["event_date"], now=now,
                        official_urls=ev["official_urls"], verdict=verdict,
                        lead_dates=[getattr(lead, "date", None) for lead, _ in pairs],
                        retained_urls=prior.get("sourceUrls") or [])
                    if blocked:
                        report.skip(ev.get("title", "event"), f"confirmation not applied: {blocked}")
                    elif not report.dry:
                        site.patch(prior["slug"], {"status":"confirmed", "addSources":[
                            {"url":r.final_url or r.url,"outlet":r.outlet} for r in sources]})
                    if not blocked and not verdict.get("new_facts"):
                        ev["published_slug"] = prior["slug"]
                        ev["needs_publish"], ev["pending_leads"] = False, []
                        desk.put("event", ev["event_id"], {k:v for k,v in ev.items() if k != "earlier_sources"},
                                 expires_at=iso_z(now+timedelta(days=7)))
                        continue
                if prior and verdict["agrees"] and not verdict.get("new_facts"):
                    ev["needs_publish"], ev["pending_leads"] = False, []
                    desk.put("event", ev["event_id"], {k:v for k,v in ev.items() if k != "earlier_sources"},
                             expires_at=iso_z(now+timedelta(days=7)))
                    continue
                if daily_count(run.index, now) >= 20 or len(report.published) >= max_stories:
                    break
                try:
                    story = run.event(ev, by_url)
                except DailyLimitError as error:
                    # Writing or the claim check is used up today; this and later events stay queued.
                    daily_limit_reached(desk, report, error.task, now)
                    paused = True
                    continue
                except ClaudeError as error:
                    report.fail(ev.get("title", "event"), f"Claude: {_why(error)}")
                    _claude_failed(desk, report, ev, f"Claude: {_why(error)}", _judged(pairs), event_leads, now)
                    continue
                except (BudgetError, SiteError):
                    raise
                except Exception as error:
                    report.fail(ev.get("title", "event"), "internal error: " + type(error).__name__)
                    continue
                if not story and run.rejection:
                    # Run.event already reported the skip; remember the verdict so it is not re-judged every run.
                    _reject(desk, report, ev, run.rejection, _judged(pairs), event_leads, now, skip=False)
                    continue
                if not story and run.claude_failure:
                    _claude_failed(desk, report, ev, run.claude_failure, _judged(pairs), event_leads, now)
                    continue
                if story:
                    ev.pop("claude_attempts", None)
                    ev["needs_publish"], ev["pending_leads"] = False, []
                    ev.update(event_date=story["eventDate"], published_slug=story["slug"], published_at=story.get("publishedAt") or iso_z(now), published_claims=" ".join([story["summary"], story["contentHtml"]]))
                    old_sources = {src["url"]:src for src in ev.get("sources", [])}
                    ev["sources"] = [{**source_snapshot(r, r.outlet, now),
                                      "versions":old_sources.get(r.final_url or r.url, {}).get("versions", [])} for r in sources]
                    ev.pop("earlier_sources", None)
                    desk.put("event", ev["event_id"], ev, expires_at=iso_z(now+timedelta(days=7)))
                    desk.put("slugmap", ev["event_id"], [r["slug"] for r in run.index if r.get("eventId") == ev["event_id"]],
                             expires_at=iso_z(now+timedelta(days=30)))
            except DeskValueTooLarge:
                # One oversized desk value skips this event; it is not an infrastructure failure.
                report.skip(ev.get("title", "event"), "desk state too large to save")
                continue
    except BudgetError:
        day = now.date().isoformat()
        if not desk.get("alerts", "budget:"+day):
            report.notices.append("Paid calls stopped: budget cap, invalid rate, or ledger unavailable.")
            desk.put("alerts", "budget:"+day, True, expires_at=iso_z(now+timedelta(days=2)))
        raise
    finally:
        for provider, status in metered.refused.items():
            detail = 'check team balance and key credit limit' if provider == 'scrapecreators' and status == 402 else 'key, credits or plan'
            report.notices.append(f"{provider} refused requests this run (HTTP {status}: {detail}); "
                                  "not charged, later calls skipped.")
        report.spent_micros = budget.spent()
    day = now.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()
    if summary_due(now, desk.get("lastrun", "daily-summary")):
        benchmarks = [r["value"] for r in desk.list("benchmark")]
        report.daily = measures(run.index, benchmarks, site.corrections(), now)
        desk.put("lastrun", "daily-summary", day)
    if args.alert_on_stall:
        publication_health(report, desk, run.index, now, len(gated), len(events))


def _deliver(report: Report, env, send) -> None:
    # The job log always gets the full report (it is sealed), so a run that finds nothing says why
    # even when Telegram is not configured.
    print("[trends] report:")
    for line in report.render_text().splitlines():
        print(f"[trends]   {line}")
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
    p.add_argument('--alert-on-stall', action='store_true', help='exit 3 once per 24h without live publication')
    p.add_argument("--max-stories", default="6", help="safety cap, at most six stories per run")
    p.add_argument("--out", default="out")
    p.add_argument("--topics", default=str(TOPICS))
    args = p.parse_args(argv)
    env = os.environ if environ is None else environ
    fixed_now = now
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
        _run(args, env, session or requests.Session(), generate, now, report, min(max_stories, 6),
             budget_clock=(lambda: fixed_now) if fixed_now is not None else (lambda: datetime.now(timezone.utc)))
    except Infra as e:
        report.fatal, code = str(e), 1
    except (BudgetError, SiteError) as e:
        report.fatal, code = f"desk or budget unavailable ({type(e).__name__})", 1
    except ClaudeError as e:
        report.fatal, code = f"Claude unavailable ({e.reason})", 1
    except Exception as e:  # never print the message: it may hold a URL
        report.fatal, code = f"internal error: {type(e).__name__}", 1
    if code:
        print(f"[trends] run failed: {report.fatal}")
    _deliver(report, env, send or telegram_send)
    return code or (3 if report.stalled else 0)


if __name__ == "__main__":
    sys.exit(main())
