"""Deterministic story gates for the Trends pipeline. Failures read `<gate>: <reason>`."""
import copy
import posixpath
import re
from datetime import date, datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from tr_site import form_encode
from tr_typography import normalize_text
from tr_writer import LINK, SOURCE_CHARS, registrable_domain

TITLE_MAX = 60
SUMMARY_MAX = 160
EVENT_MAX_AGE_DAYS = 3
SOURCE_WINDOW_DAYS = 7
REPEAT_WINDOW_DAYS = 2
SITE_TREND = "https://www.marineradar.com/trends/"
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# HARD style rules ported from marineradar-trends/scripts/humanize-check.mjs
BANNED_WORDS = [
    "delve", "tapestry", "underscore", "underscores", "underscoring", "showcase",
    "showcases", "showcasing", "leverage", "leverages", "leveraging", "robust",
    "realm", "landscape", "testament", "navigate", "navigating", "foster",
    "fostering", "garner", "garnered", "pivotal", "multifaceted", "nuanced",
    "intricate", "comprehensive", "seamless", "seamlessly", "boasts", "boasting",
    "renowned", "world-renowned", "world-class", "state-of-the-art", "cutting-edge",
    "firstly", "secondly", "thirdly", "moreover", "furthermore", "additionally",
    "importantly", "arguably", "overall",
]
HARD_PHRASES = [
    "serves as", "serve as", "stands as", "emerges as", "emerged as",
    "not only", "it's not just", "it is not just", "not just a", "but also",
    "experts say", "industry observers", "sources suggest", "it is widely believed",
    "many believe", "it is believed that",
    "it is worth noting", "it's worth noting", "needless to say",
    "in conclusion", "in summary", "to summarize", "to sum up", "a testament to",
    "in today's world", "when it comes to", "at the end of the day",
    "i hope this helps", "here's the", "certainly,", "as an ai",
]
WORD_RE = re.compile(r"(?<!\w)(" + "|".join(re.escape(w) for w in BANNED_WORDS) + r")(?!\w)", re.I)
PHRASE_RE = re.compile("(" + "|".join(re.escape(p) for p in HARD_PHRASES) + ")", re.I)
TRAILING_ING = re.compile(
    r",\s+(highlighting|underscoring|marking|showcasing|reflecting|demonstrating|signalling|signaling|"
    r"emphasizing|cementing|solidifying|illustrating|reinforcing)\b", re.I)
STYLE_RULES = [
    (re.compile(r"[—–]"), "em/en dash"),
    (re.compile(r"[‘’“”]"), "curly quote"),
    (re.compile(r"\*\*|__|^#{1,6}\s|\s#{1,6}\s", re.M), "markdown emphasis or header"),
    (re.compile(r"!"), "exclamation mark"),
    (re.compile("[\U0001F000-\U0001FAFF☀-➿←-⇿⬀-⯿]"), "emoji or symbol"),
]

NUMBER_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december"]
MONTH_WORDS = MONTHS + ["jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"]
MONTH_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(MONTH_WORDS) + r")(?![A-Za-z])", re.I)
BARE_URL_RE = re.compile(r"https?://|www\.", re.I)


def _numbers(text: str) -> set[str]:
    out = set()
    for m in NUMBER_RE.findall(text or ""):
        n = m.replace(",", "")
        whole, _, frac = n.partition(".")
        whole = whole.lstrip("0") or "0"
        out.add(f"{whole}.{frac}" if frac else whole)
    return out


def _day(v) -> date | None:
    if isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}", v):
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def _subject_value(s) -> str:
    return str(s.get("value", "")) if isinstance(s, dict) else str(s)


def _index_subjects(row) -> set[str]:
    out = set()
    for s in row.get("subjects") or []:
        v = _subject_value(s).strip().lower()
        if not v:
            continue
        out.add(v)
        if not isinstance(s, dict) and ":" in v:
            out.add(v.split(":", 1)[1])
    return out


def _url_value(u) -> str:
    return str(u.get("url", "")) if isinstance(u, dict) else str(u)


def _norm_url(u: str) -> str:
    """Scheme ignored, host IDNA-lowercased without www. or default port, dot-segments resolved, query
    canonicalised (form-encoded, tracking params and fragment dropped), no trailing slash.
    An unparseable URL becomes a sentinel that only matches an identical raw string."""
    raw = (u or "").strip()
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        port = parts.port
        pairs = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return "\0raw:" + raw
    if host.startswith("www."):
        host = host[4:]
    try:
        host = host.encode("idna").decode()
    except UnicodeError:
        pass
    if port and port not in (80, 443):
        host += f":{port}"
    path = posixpath.normpath(parts.path) if parts.path else ""
    path = "" if path in (".", "/") else path.rstrip("/")
    kept = [(k, v) for k, v in pairs if not re.match(r"(utm_.*|fbclid|gclid)$", k, re.I)]
    query = "?" + form_encode(kept) if kept else ""
    return f"{host}{path}{query}"


def _plain(t: str) -> str:
    """Markdown links reduced to their anchor text."""
    return LINK.sub(lambda m: m.group(1), t)


def _texts(d) -> list[tuple[str, str]]:
    out = [("title", d["title"]), ("summary", d["summary"])]
    out += [("paragraph", p) for p in d["paragraphs"]]
    out += [(f"social {k}", v) for k, v in (d.get("social") or {}).items() if isinstance(v, str)]
    return out


def _gate_style(d) -> str | None:
    hits = []
    for where, raw in _texts(d):
        t = _plain(raw)
        for m in WORD_RE.finditer(t):
            hits.append(f'banned word "{m.group(1).lower()}" in {where}')
        for m in PHRASE_RE.finditer(t):
            hits.append(f'banned phrase "{m.group(1).lower()}" in {where}')
        if TRAILING_ING.search(t):
            hits.append(f"trailing -ing clause in {where}")
        for rx, msg in STYLE_RULES:
            if rx.search(t):
                hits.append(f"{msg} in {where}")
    return "style: " + "; ".join(dict.fromkeys(hits))[:300] if hits else None


def _today(now) -> date:
    return now.astimezone(timezone.utc).date() if isinstance(now, datetime) else now


def stale_event(event_date: str | None, now) -> bool:
    """Only a real development day in the current UTC news window is fresh."""
    day = _day(event_date)
    return not day or event_date != day.isoformat() or not 0 <= (_today(now) - day).days <= EVENT_MAX_AGE_DAYS


def _source_date(source):
    values = [getattr(source, k, None) for k in ('published', 'modified', 'development_date')]
    return max((v for v in values if _day(v)), key=lambda v: _day(v), default=None)


def _gate_sources(sources, event, now, lead_dates, status=None, official_urls=(), verdict=None, retained_urls=()) -> str | None:
    verdict = verdict or {}
    official = any(s.url in official_urls or s.final_url in official_urls for s in sources)
    correction = verdict.get('same_source_correction', False)
    need = 1 if status == 'developing' or official or correction else 2
    if verdict.get('agrees') is False and not correction:
        need = 2
    if len(sources) < need:
        return f"sources: need at least {need} sources, got {len(sources)}"
    bad = [s.url for s in sources if not s.ok]
    if bad:
        return f"sources: not ok: {bad[0]}"
    if status not in (None, 'developing', 'confirmed'):
        return "sources: invalid story status"
    if status == 'developing':
        named = {r.get('url') for r in verdict.get('sources', []) if r.get('outlet')}
        if not any(s.url in named or s.final_url in named for s in sources):
            return "sources: Developing needs a named source"
    if status in (None, 'confirmed') and not official and not correction:
        if len({registrable_domain(s.final_url or s.url) for s in sources} - {""}) < 2:
            return "sources: need at least 2 different domains"
        if verdict and verdict.get('independent', 0) < 2:
            return "sources: confirmation needs 2 independent origins"
    if status == 'confirmed' and verdict.get('agrees') is False:
        return "sources: conflicting claims cannot be confirmed"
    ev = _day(event)
    if not ev:
        return "sources: invalid event_date"
    for s in sources:
        if s.url in retained_urls or s.final_url in retained_urls:
            continue
        pub = _day(_source_date(s))
        if pub and abs((pub - ev).days) > SOURCE_WINDOW_DAYS:
            return f"sources: {s.url} published {_source_date(s)}, more than {SOURCE_WINDOW_DAYS} days from the event"
    today = _today(now)
    leads = list(lead_dates or [])
    for i, source in enumerate(sources):
        if source.url in retained_urls or source.final_url in retained_urls:
            continue
        for raw in (max((leads[i] if i < len(leads) else None, _source_date(source)), key=lambda value: _day(value) or date.min),):
            known = _day(raw)
            if known and (today - known).days > SOURCE_WINDOW_DAYS:
                return (f"sources: stale source ({raw[:10]}), more than {SOURCE_WINDOW_DAYS} days before the run: "
                        f"{source.url}")
    return None


def check_confirmation_sources(sources, *, index, event_id, development_date, now, official_urls=(),
                               verdict=None, lead_dates=None, retained_urls=()) -> str | None:
    """The source gate a Developing story must pass before it is upgraded to Confirmed in place (no new
    draft): every source a live article off a redirect wrapper, the confirmed-status source rules
    (count, independent origins, dates; official authority only from URLs checked after redirects) and
    no source already used by another event's story. Returns the first failure, or None."""
    from tr_links import WRAPPER_HOSTS
    for s in sources:
        final = s.final_url or s.url
        if not s.ok:
            return f"sources: not ok: {s.url}"
        if (urlsplit(final).hostname or "").lower() in WRAPPER_HOSTS:
            return f"sources: redirect wrapper is not a source: {final[:80]}"
    failure = _gate_sources(sources, development_date, now, lead_dates, 'confirmed', official_urls, verdict,
                            set(retained_urls))
    if failure:
        return failure
    urls = {_norm_url(u) for s in sources for u in (s.url, s.final_url) if u}
    for row in index:
        used = {_norm_url(_url_value(u)) for u in row.get("sourceUrls") or []}
        if urls & used and row.get("eventId") != event_id:
            return f"repeat: source already used by {row.get('slug', '?')}"
    return None


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _date_phrases(day: date) -> list[re.Pattern]:
    """`day` written as a source would: 2026-11-28, November 28, Nov. 28th, 28 Nov, 28th of November."""
    names = [MONTHS[day.month - 1], MONTHS[day.month - 1][:3]] + (["sept"] if day.month == 9 else [])
    mon = "(?:" + "|".join(names) + r")\.?"
    d = rf"0?{day.day}(?:st|nd|rd|th)?"
    return [re.compile(re.escape(day.isoformat())),
            re.compile(rf"(?<![A-Za-z]){mon}\s+{d}(?!\d)", re.I),
            re.compile(rf"(?<!\d){d}\s+(?:of\s+)?{mon}(?![A-Za-z])", re.I)]


def _gate_event_date(event_date, sources, *, fresh=False) -> str | None:
    """The event date must be one a source supports: written out in its text, the source's own publish date,
    or a weekday the text names within the 6 days before that publish date ("on Saturday")."""
    ev = _day(event_date)
    if not ev:
        return "date: invalid event_date"
    weekday = re.compile(rf"(?<![A-Za-z]){WEEKDAYS[ev.weekday()]}(?![A-Za-z])", re.I)
    for s in sources:
        text = (s.text or "")[:SOURCE_CHARS]
        if any(p.search(text) for p in _date_phrases(ev)):
            return None
        pub = _day(_source_date(s) if fresh else s.published)
        if pub == ev or (pub and 0 < (pub - ev).days <= 6 and weekday.search(text)):
            return None
    return f"date: event date {ev.isoformat()} is not supported by any source"


def _gate_facts(d, sources, earlier_sources=(), verdict=None) -> tuple[list[str], list[dict]]:
    fails = []
    verdict = verdict or {}
    sheet = verdict.get('evidence')
    src_texts = []
    for source in sources:
        text = '\n'.join(sheet.get(source.final_url or source.url, [])) if sheet is not None else source.text
        src_texts.append(normalize_text((text or '')[:SOURCE_CHARS]))
    known = set().union(*(_numbers(t) for t in src_texts)) if src_texts else set()
    missing = set()
    historical = earlier_sources if verdict.get('agrees') is False or verdict.get('same_source_correction') else []
    for _, raw in _texts(d):
        # Old numbers are evidence only in the sentence attributing the earlier report.
        for sentence in re.split(r'(?<=[.!?])\s+', _plain(raw)):
            allowed = set(known)
            if re.search(r'\b(earlier|previously|originally|corrected|reports?|reported)\b', sentence, re.I):
                for earlier in historical:
                    outlet = earlier.get('outlet', '') if isinstance(earlier, dict) else getattr(earlier, 'outlet', '')
                    text = earlier.get('text', '') if isinstance(earlier, dict) else earlier.text
                    if outlet and re.search(r'(?<!\w)' + re.escape(normalize_text(outlet)) + r'(?!\w)', sentence, re.I):
                        allowed |= _numbers(text[:SOURCE_CHARS])
            missing |= _numbers(sentence) - allowed
    missing = sorted(missing)
    if missing:
        fails.append(f"facts: number not in any source: {', '.join(missing[:5])}")
    kept = []
    for s in d["subjects"]:
        v = _subject_value(s).strip()
        rx = re.compile(r"(?<!\w)" + re.escape(v) + r"(?!\w)", re.I)
        if v and any(rx.search(t) for t in src_texts):
            kept.append(s)
    if not kept:
        fails.append("facts: no supported subject")
    return fails, kept


def _gate_links(d, index, related_texts) -> str | None:
    slugs = {r.get("slug") for r in index}
    linked_slugs = set()
    for p in d["paragraphs"]:
        for m in LINK.finditer(p):
            anchor, url = m.group(1), m.group(2)
            if not anchor.strip():
                return f"links: empty anchor for {url[:80]}"
            slug = url[len(SITE_TREND):] if url.startswith(SITE_TREND) else ""
            if not SLUG_RE.match(slug):
                return f"links: only {SITE_TREND}<slug> links are allowed, got {url[:80]}"
            if slug not in slugs:
                return f"links: slug not in the index: {slug}"
            linked_slugs.add(slug)
            text = related_texts.get(slug, "")
            known = _numbers(text)
            for n in _numbers(anchor):
                if n not in known:
                    return f'links: anchor number {n} not in story {slug}'
            for mo in MONTH_RE.findall(anchor):
                if not re.search(r"(?<![A-Za-z])" + re.escape(mo) + r"(?![A-Za-z])", text, re.I):
                    return f"links: anchor month {mo} not in story {slug}"
        if BARE_URL_RE.search(LINK.sub(lambda m: m.group(1), p)):
            return "links: bare URL in text"
    if d.get('follow_up_of') and d['follow_up_of'] not in linked_slugs:
        return f"links: follow-up must link to predecessor: {d['follow_up_of']}"
    return None


def _gate_repeat(d, sources, index, subjects, event, event_id=None, new_development=None) -> str | None:
    urls = {_norm_url(u) for s in sources for u in (s.url, s.final_url) if u}
    mine = {_subject_value(s).strip().lower() for s in subjects}
    ev = _day(event)
    for row in index:
        seen = {_norm_url(_url_value(u)) for u in row.get("sourceUrls") or []}
        if urls & seen and not (event_id and row.get("eventId") == event_id):
            return f"repeat: source already used by {row.get('slug', '?')}"
    if event_id:
        previous = [row for row in index if row.get('eventId') == event_id]
        if previous and not (new_development and d.get('follow_up_of') in {r.get('slug') for r in previous}):
            return "repeat: event already published without a new development"
        return None
    for row in index:
        if d.get("follow_up_of") and row.get("slug") == d["follow_up_of"]:
            continue
        when = _day(row.get("eventDate")) or _day(row.get("publishedAt"))
        shared = mine & _index_subjects(row)
        if shared and (not when or not ev or abs((when - ev).days) <= REPEAT_WINDOW_DAYS):
            return f'repeat: {row.get("slug", "?")} covers "{sorted(shared)[0]}" within {REPEAT_WINDOW_DAYS} days'
    return None


def check_story(draft, *, sources, index, related_texts, event_date, now, lead_dates=None,
                event_id=None, development_date=None, status=None, official_urls=(), agreement_verdict=None,
                earlier_sources=(), new_development=None):
    """`now` is the run's time (gate 3 fails a source dated more than 7 days before it); `lead_dates`
    are the news leads' dates in source order (None where unknown)."""
    d = copy.deepcopy(draft)
    failures = []
    if len(d["title"]) > TITLE_MAX:
        failures.append(f"title: {len(d['title'])} characters, limit {TITLE_MAX}")
    if len(d["summary"]) > SUMMARY_MAX:
        failures.append(f"summary: {len(d['summary'])} characters, limit {SUMMARY_MAX}")
    earlier = [SimpleNamespace(text=s.get('text', ''), published=s.get('published')) if isinstance(s, dict) else s
               for s in earlier_sources]
    dev = development_date if development_date is not None else event_date
    incident_day, dev_day = _day(event_date), _day(dev)
    if not dev_day or dev_day > _today(now) or (event_date is not None and (not incident_day or incident_day > dev_day)):
        failures.append('date: incident and development dates must be real, ordered, and not future')
    elif development_date is not None and stale_event(dev, now):
        failures.append('date: stale development')
    if event_date is None and d.get('follow_up_of') and any(
            row.get('slug') == d['follow_up_of'] and row.get('eventDate') for row in index):
        failures.append('date: missing retained incident date')
    incident_sources = earlier + list(sources) if d.get('follow_up_of') else sources
    retained_urls = {s.get('url') if isinstance(s, dict) else getattr(s, 'url', None) for s in earlier_sources} \
        if d.get('follow_up_of') and development_date else set()
    for g in (_gate_style(d), _gate_sources(sources, dev, now, lead_dates, status, official_urls, agreement_verdict, retained_urls),
              _gate_event_date(event_date, incident_sources) if event_date is not None else None,
              _gate_event_date(dev, sources, fresh=True) if development_date else None):
        if g:
            failures.append(g)
    verdict = agreement_verdict or {}
    if verdict.get('agrees') is False:
        prose = ' '.join(d['paragraphs'])
        for outlet in verdict.get('required_attributions', []):
            if not re.search(r'(?<!\w)' + re.escape(normalize_text(outlet)) + r'(?!\w)', prose, re.I):
                failures.append('attribution: missing conflicting source ' + outlet)
    fact_fails, kept = _gate_facts(d, sources, earlier_sources, verdict)
    failures += fact_fails
    d["subjects"] = kept
    for g in (_gate_links(d, index, related_texts), _gate_repeat(d, sources, index, kept, event_date, event_id, new_development)):
        if g:
            failures.append(g)
    return failures, d
