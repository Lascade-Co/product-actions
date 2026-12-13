"""The one Telegram message a Trends pipeline run sends (HTML parse mode)."""
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from notify import escape

LIMIT = 4096
NO_STORY = "No new qualifying story this run."


@dataclass
class Report:
    dry: bool
    published: list[tuple[str, str, list[tuple[str, str]]]] = field(default_factory=list)  # title, url, sources
    skipped: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    providers_failed: list[str] = field(default_factory=list)
    fatal: str = ""
    stalled: bool = False
    limited: bool = False
    spent_micros: int | None = None
    daily: dict = field(default_factory=dict)
    notices: list[str] = field(default_factory=list)

    def publish(self, title: str, url: str, sources: list[tuple[str, str]]) -> None:
        self.published.append((title, url, sources))

    def skip(self, what: str, reason: str) -> None:
        self.skipped.append((what, reason))

    def fail(self, what: str, reason: str) -> None:
        self.failed.append((what, reason))

    def render(self) -> str:
        """The Telegram message: HTML, capped at Telegram's length limit."""
        return _cap(self._lines(escape, lambda s: f"<b>{s}</b>"))

    def render_text(self) -> str:
        """The same report as plain text for the job log, which has no length limit."""
        return "\n".join(self._lines(str, str))

    def _lines(self, esc, bold) -> list[str]:
        head = (bold("DRY RUN") + " " if self.dry else "") + bold("Trends pipeline")
        lines = [head]
        if self.spent_micros is not None:
            lines.append(f"Month spend: ${self.spent_micros / 1_000_000:.2f} / $150")
        lines.extend(esc(n) for n in self.notices)
        if self.daily:
            lines.append(bold("Daily measures"))
            lines.extend(esc(f"{'editorial_takedowns_corrections' if k == 'wrong_stories' else k}: {v}")
                         for k, v in self.daily.items())
        if self.fatal:
            lines.append(f"{bold('Run failed:')} {esc(self.fatal)}")
        verb = "Would publish" if self.dry else "Published"
        for title, url, sources in self.published:
            lines.append(f"{verb}: {bold(esc(title))}")
            lines.append(esc(url))  # plain text: Telegram links it, and no quote can break an href
            for outlet, src in sources:
                lines.append(f"  {esc(outlet)}: {esc(src)}")
        for what, reason in self.skipped:
            lines.append(f"Skipped: {esc(what)} ({esc(reason)})")
        for what, reason in self.failed:
            lines.append(f"{bold('Failed:')} {esc(what)} ({esc(reason)})")
        if self.providers_failed:
            # Sweep, social and targeted searches each report failures; name each provider once.
            lines.append("News providers failed: " + esc(", ".join(dict.fromkeys(self.providers_failed))))
        if not self.published and not self.fatal:
            if self.failed or self.providers_failed:
                lines.append('No publication: processing or provider failures occurred.')
            elif self.limited:
                lines.append('No publication: daily processing limit reached.')
            elif self.skipped:
                lines.append('No publication: see skipped items above.')
            else:
                lines.append(NO_STORY)
        return lines


def summary_due(now, last_day):
    local = now.astimezone(ZoneInfo("America/Los_Angeles"))
    return (local.hour, local.minute) >= (5, 45) and last_day != local.date().isoformat()


def _timestamp(raw):
    # A date without a time cannot support the time-to-live measure.
    if not isinstance(raw, str) or "T" not in raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return value if value.tzinfo else None
    except ValueError:
        return None


def publication_health(report, desk, index, now, lead_count, event_count):
    """Use server publication times, not event dates, updates, or preview timestamps."""
    if report.dry or report.published:
        return
    latest = max((dt for row in index if (dt := _timestamp(row.get('publishedAt'))) and dt <= now), default=None)
    cutoff = now - timedelta(hours=24)
    if (latest and latest > cutoff) or desk.get('alerts', 'publication-stall'):
        return

    # This particular half-hour can be quiet. Include recent desk decisions, counting each event once.
    reasons = Counter()
    for row in desk.list('event'):
        event = row['value']
        decision = event.get('rejected') or event.get('claude_attempts') or {}
        when = _timestamp(decision.get('at') or event.get('updated_at'))
        if decision.get('reason') and when and cutoff <= when <= now:
            reasons[decision['reason'][:120]] += 1
    summary = '; '.join(f'{count} × {reason}' for reason, count in reasons.most_common(5))
    last = latest.isoformat() if latest else 'none in the 30-day index'
    report.stalled = True
    report.notices.insert(0, f'ALERT: No Trends publication in 24 hours. Last publication: {last}. '
                             f'This run: {lead_count} link-checked leads, {event_count} events, '
                             f'{len(report.failed)} failures, {len(report.skipped)} skips.'
                             + (f' Recent blocked events: {summary}.' if summary else ''))
    desk.put('alerts', 'publication-stall', True, expires_at=(now + timedelta(hours=24)).isoformat().replace('+00:00', 'Z'))


def measures(index, leads, corrections, now, traffic=None):
    benchmark = {l.get("url") or l.get("event_id"): l for l in leads
                 if l.get("benchmark") and (l.get("importance") or 0) >= 3 and (l.get("url") or l.get("event_id"))}
    published_events = {r.get("eventId") for r in index if r.get("eventId")}
    published_urls = {url for r in index for url in r.get("sourceUrls", [])}
    published_urls.update(source["url"] for r in index for source in r.get("newsSources", []) if source.get("url"))
    covered = {key for key, lead in benchmark.items()
               if lead.get("event_id") in published_events or lead.get("url") in published_urls}
    earliest = {}
    for lead in leads:
        stamp = _timestamp(lead.get("published_at"))
        event_id = lead.get("event_id")
        if stamp and event_id:
            earliest[event_id] = min(stamp, earliest.get(event_id, stamp))
    first_publication = {}
    for row in index:
        published = _timestamp(row.get("publishedAt"))
        event_id = row.get("eventId")
        if published and event_id:
            first_publication[event_id] = min(published, first_publication.get(event_id, published))
    delays = [(published - earliest[event_id]).total_seconds() / 60
              for event_id, published in first_publication.items()
              if event_id in earliest and published >= earliest[event_id]]
    return {
        "coverage": f"{len(covered)}/{len(benchmark)}",
        "benchmark_unscored": sum(l.get("url") is not None and l.get("importance") is None for l in leads),
        "median_minutes": round(median(delays), 1) if delays else "not measured (no timed leads)",
        "wrong_stories": len(corrections) if corrections is not None else "not measured (corrections unavailable)",
        "desk_corrections": len({r['slug'] for r in index if r.get('slug') and r.get('correctedBy')}),
        "unconfirmed_72h": sum(r.get("status") == "developing" and bool(_timestamp(r.get("publishedAt")))
                               and now - _timestamp(r["publishedAt"]) >= timedelta(hours=72) for r in index),
        "traffic": traffic or "not measured (Search Console access not configured)",
    }


def _cap(lines: list[str]) -> str:
    """Join whole lines up to Telegram's limit, so no tag is ever cut in half."""
    more = "… (truncated)"
    out, size = [], 0
    for i, line in enumerate(lines):
        add = len(line) + (1 if out else 0)
        if size + add > LIMIT - len(more) - 1 and i < len(lines) - 1 or size + add > LIMIT:
            out.append(more)
            break
        out.append(line)
        size += add
    return "\n".join(out)
