"""Maritime news search: Gemini and ScrapeCreators leads, as find-news.mjs does."""
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

from tr_links import WRAPPER_HOSTS, resolve_redirects

TIMEOUT = 30
RETRIES = 2
CACHE_LEADS = 100  # leads cached per targeted query; keeps each desk value far below its size limit
BACKOFF = 0.4
WINDOW_HOURS = 48
GIVE_UP_AFTER = 2  # consecutive failed topics before a provider is skipped

_sleep = time.sleep

ROUTINE = re.compile(r"\b(eta|en route|departed|arriv\w*|berth\w*|position|knots)\b", re.I)
NEWSWORTHY = re.compile(
    r"\b(fire|collision|seiz\w*|attack|explosion|sank|aground|detain\w*|closure|strike|spill|hijack\w*)\b", re.I)
DATE_LINE = re.compile(r"^[\s>*\-•\d.)]*\**\[?(\d{4}-\d{2}-\d{2})\b")
TRACKING_PARAM = re.compile(r"^(utm_\w+|fbclid|gclid|mc_cid|mc_eid|ocid|cmpid)$", re.I)


@dataclass
class Lead:
    url: str
    title: str
    outlet: str
    date: str | None
    provider: str
    topic: str
    first_seen: str | None = None
    published_at: str | None = None


class ProviderError(Exception):
    """A provider call failed; the message never carries the URL or key."""


def _prompt(topic: str, now: datetime, bullet_dates: bool) -> str:
    today = now.strftime("%Y-%m-%d")
    base = (
        f'Today is {today}. Using web search, find genuinely newsworthy maritime events about "{topic}" '
        f"from the last {WINDOW_HOURS} hours. Newsworthy = an incident, seizure, attack, collision, fire, "
        f"grounding, closure, strike, spill or a major geopolitical disruption affecting ships. NOT ETAs, "
        f"routine positions or port calls. "
    )
    fmt = ("List up to 6 items, each on its own line STARTING with the date as YYYY-MM-DD, then the event "
           "and the outlet. " if bullet_dates else
           "For each story give one line starting with the date (YYYY-MM-DD), then the event and the outlet. ")
    return base + fmt + "If there is none, reply exactly NONE."


def _credit_refusal(resp):
    # https://docs.scrapecreators.com/response-codes.md — never echo response text.
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        if body.get('error') == 'api_key_credit_limit_exceeded':
            return 'HTTP 402: key credit limit reached'
        if str(body.get('message')).startswith("Looks like you're out of credits"):
            return 'HTTP 402: team out of credits'
    return 'HTTP 402: check team balance and key credit limit'


def _search_rows(payload, fields):
    """Only an explicit result array can represent a successful empty search."""
    if isinstance(payload, dict) and payload.get('success') is not False:
        for field in fields:
            if isinstance(payload.get(field), list):
                return payload[field]
    raise ProviderError('unexpected search response')


def _post_json(session, url, **kw):
    """POST/GET with retries on 5xx and network errors. Raises ProviderError without leaking the URL."""
    method = kw.pop("method", "post")
    last = "unknown"
    provider = 'gemini' if 'generativelanguage.googleapis.com' in url else 'scrapecreators'
    refused = getattr(session, 'refused', None) or {}
    if provider in refused:
        # The provider already refused this run (key, credits or plan); do not send it again.
        raise ProviderError(f"HTTP {refused[provider]} earlier this run")
    for i in range(RETRIES + 1):
        try:
            if hasattr(session, 'paid_request'):
                resp = session.paid_request(provider, method.upper(), url, timeout=TIMEOUT, **kw)
            else:
                resp = getattr(session, method)(url, timeout=TIMEOUT, **kw)
            if resp.status_code < 500:
                if provider == 'scrapecreators' and resp.status_code == 402:
                    raise ProviderError(_credit_refusal(resp))
                if resp.status_code >= 400:
                    raise ProviderError(f"HTTP {resp.status_code}")
                try:
                    return resp.json()
                except ValueError:
                    raise ProviderError("malformed JSON") from None
            last = f"HTTP {resp.status_code}"
        except requests.RequestException as e:
            last = type(e).__name__
        if i < RETRIES:
            _sleep(BACKOFF * (i + 1))
    raise ProviderError(last)


DOMAIN_LIKE = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}$", re.I)


def _outlet(url: str, fallback: str = "") -> str:
    """Host of the URL; for a redirect wrapper the provider's domain-like title, else '' (recompute later)."""
    host = re.sub(r"^www\.", "", (urlparse(url).hostname or "").lower())
    fb = re.sub(r"^www\.", "", fallback.strip().lower())
    if urlparse(url).hostname in WRAPPER_HOSTS:
        return fb if DOMAIN_LIKE.match(fb) else ""
    return host or fallback.strip()


def _is_none(text: str) -> bool:
    return not text or bool(re.match(r"\s*none\b", text, re.I))


def _line_around(text: str, needle: str) -> str:
    """The answer line containing `needle` (empty when absent)."""
    if not needle:
        return ""
    idx = text.find(needle)
    if idx < 0:
        return ""
    start = text.rfind("\n", 0, idx) + 1
    end = text.find("\n", idx)
    return text[start:end if end >= 0 else len(text)]


def _line_date(line: str) -> str | None:
    m = DATE_LINE.match(line)
    return m.group(1) if m else None


def _norm_date(v) -> str | None:
    if isinstance(v, str):
        m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", v)
        if m:
            return m.group(1)
    return None


def _gemini(session, topic, now, keys):
    from tr_budget import GEMINI_MODEL, SEARCH_OUTPUT_TOKENS
    model = keys.get("gemini_model") or GEMINI_MODEL
    j = _post_json(
        session,
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"Content-Type": "application/json", "x-goog-api-key": keys["gemini"]},
        json={"contents": [{"parts": [{"text": _prompt(topic, now, False)}]}],
              "tools": [{"google_search": {}}],
              "generationConfig": {"maxOutputTokens": SEARCH_OUTPUT_TOKENS, "thinkingConfig": {"thinkingBudget": 0}}},
    )
    cand = (j.get("candidates") or [{}])[0]
    text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or []).strip()
    if _is_none(text):
        return []
    meta = cand.get("groundingMetadata") or {}
    chunks = meta.get("groundingChunks") or []
    lines_for: dict[int, list[str]] = {}
    for sup in meta.get("groundingSupports") or []:
        line = _line_around(text, (sup.get("segment") or {}).get("text", ""))
        for ci in sup.get("groundingChunkIndices") or []:
            lines_for.setdefault(ci, []).append(line)
    out = []
    for ci, c in enumerate(chunks):
        web = c.get("web") or {}
        if not web.get("uri"):
            continue
        lines = [ln for ln in lines_for.get(ci, []) if ln]
        date = next((d for d in map(_line_date, lines) if d), None)
        title = (web.get("title") or "").strip()
        # Grounding often labels a citation with only its domain. Use only a line actually
        # mapped to this citation, never the query or the whole multi-incident answer.
        headline = title
        if not title or DOMAIN_LIKE.fullmatch(title):
            headline = next((DATE_LINE.sub('', line).strip()[:300] for line in lines if worth_searching(line)), title)
        out.append((web["uri"], headline, _outlet(web["uri"], title), date, " ".join(lines)))
    return out


def _scrapecreators(session, topic, now, keys):
    j = _post_json(
        session, "https://api.scrapecreators.com/v1/google/search", method="get",
        headers={"x-api-key": keys["scrapecreators"]},
        params={"query": f"{topic} news", "region": "US", "date_posted": "last-day"},
    )
    out = []
    for r in _search_rows(j, ('results',))[:8]:
        url = r.get("url")
        if not url:
            continue
        title = (r.get("title") or "").strip()
        out.append((url, title, _outlet(url, str(r.get("source") or "")), _norm_date(r.get("date")),
                    str(r.get("description") or r.get("snippet") or "")))
    return out


PROVIDERS = [("gemini", _gemini), ("scrapecreators", _scrapecreators)]


def strip_tracking(url: str) -> str:
    """The URL without tracking query params (utm_*, fbclid, ...) or fragment; everything else as given."""
    try:
        p = urlparse(url.strip())
    except ValueError:
        return url
    if not p.query and not p.fragment:
        return url.strip()
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAM.match(k)]
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q), ""))


def normalize_url(url: str) -> str:
    p = urlparse(url.strip())
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAM.match(k)]
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, "", urlencode(q), ""))


def _routine_only(text: str) -> bool:
    return bool(ROUTINE.search(text)) and not NEWSWORTHY.search(text)


# A headline earns a paid follow-up search only if it names something maritime AND an incident.
# Either alone lets in noise: "Port Vale boss purring with winning goal", "The Anchor Held, But The
# Ship Is Rocking" (markets), "Punta Gorda Public Works ... storm maintenance".
MARITIME_TERM = re.compile(
    r"\b(ships?|shipping|vessels?|tankers?|freighters?|carriers?|bulkers?|boxships?|container ?ships?|"
    r"cargo ?ships?|ports?|harbou?rs?|anchorage|terminals?|straits?|canal|maritime|naval|navy|"
    r"coast ?guard|at sea|on board|m/?v|m/?t|seafarers?|sailors?|ferr(?:y|ies)|cruise|yachts?|tugs?|barges?|trawlers?|"
    r"fishing boats?|boats?|lng|lpg|vlcc|offshore|ukmto|hormuz|suez|bab[- ]el[- ]mandeb|"
    r"red sea|malacca|bosphorus|panama canal)\b", re.I)
INCIDENT_TERM = re.compile(
    r"\b(fires?|blaze|ablaze|burn\w*|collision|collid\w*|seiz\w*|attack\w*|struck|hit|explosions?|"
    r"blasts?|explod\w*|sank|sinks?|sinking|sunk|capsiz\w*|aground|grounded|grounding|detain\w*|"
    r"closures?|closed|closes?|reopen\w*|shutdowns?|shut|strikes?|spills?|leak\w*|hijack\w*|pirac\w*|pirates?|boarded|missing|"
    r"rescued?|dead|deaths?|killed|injur\w*|disabled|adrift|drones?|missiles?|projectiles?|blockade\w*|"
    r"congestion|delays?|disrupt\w*|halt\w*|suspend\w*|evacuat\w*|abandon\w*|distress|mayday|"
    r"typhoon|cyclone|hurricane|storm|incident|accident|emergency|sanction\w*|diverts?|diverted)\b", re.I)


RETROSPECTIVE = re.compile(
    r'\b(anniversary|on this day|years? ago|naval history|history of|remembering|throwback|'
    r'(?:sank|sunk|sinking|wrecked|lost) (?:in|during) (?:wwii|world war (?:ii|two)|(?:18|19)\d\d)|'
    r'(?:18|19)\d\d (?:ship|vessel|tanker|ferry) (?:collision|fire|disaster|sinking))\b', re.I)
# Strip ambiguous uses instead of rejecting the whole article: e.g. rates can rise after a real attack.
AMBIGUOUS = re.compile(
    r'\b(?:port vale|ports? in a storm|port [\w-]+ (?:senior|resident|driver|man|woman)|'
    r'cruise (?:company|operator|business)|(?:air|wireless|mobile|insurance) carriers?|port of [\w -]{1,40} airport|'
    r'(?:rates?|prices?|shares?|profits?|stocks?|earnings) (?:hit|strike|struck))\b', re.I)


def worth_searching(title: str) -> bool:
    """Require both maritime context and a current disruption before spending a search slot."""
    text = AMBIGUOUS.sub(' ', str(title or ''))
    return bool(MARITIME_TERM.search(text) and INCIDENT_TERM.search(text) and not RETROSPECTIVE.search(text))


def _news_result(lead, context):
    host = (urlparse(lead.url).hostname or '').lower().rstrip('.')
    if not host or host == 'wikipedia.org' or host.endswith('.wikipedia.org'):
        return False
    # A search phrase is not evidence of relevance. A short headline can still be supported
    # by its own snippet or article slug. Never test the query string or publisher hostname.
    slug = re.sub(r'[-_/]+', ' ', urlparse(lead.url).path)
    return worth_searching(context) or (not RETROSPECTIVE.search(lead.title) and worth_searching(f'{lead.title} {slug}'))


def find_news(session, topics: list[str], now: datetime, keys: dict, *, providers=None) -> tuple[list[Lead], list[str]]:
    """Leads from every provider for every topic, plus the names of providers that failed."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = (now - timedelta(hours=WINDOW_HOURS)).astimezone(timezone.utc).strftime("%Y-%m-%d")
    failed: list[str] = []
    providers = PROVIDERS if providers is None else providers
    streak = {name: 0 for name, _ in providers}
    active = {}
    for name, fn in providers:
        if keys.get(name):
            active[name] = fn
        else:
            failed.append(f"{name}: no key")

    raw = []  # (Lead, context text)
    for topic in topics:
        for name, fn in list(active.items()):
            try:
                rows = fn(session, topic, now, keys)
                streak[name] = 0
            except (ProviderError, AttributeError, TypeError, KeyError, IndexError, ValueError) as e:
                if name not in failed:
                    failed.append(name)
                streak[name] += 1
                reason = str(e) if isinstance(e, ProviderError) else type(e).__name__
                print(f"[tr_news] {name}: {reason}")
                if streak[name] >= GIVE_UP_AFTER or name in getattr(session, 'refused', {}):
                    del active[name]
                continue
            for url, title, outlet, date, ctx in rows:
                raw.append((Lead(url, title, outlet, date, name, topic,
                                 first_seen=now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")), f"{title} {ctx}"))

    def merge(items):
        """Collapse copies of one URL: first non-None date, contexts joined."""
        merged: dict[str, list] = {}
        for lead, ctx in items:
            key = normalize_url(lead.url)
            if key not in merged:
                merged[key] = [lead, ctx]
                continue
            m = merged[key]
            if m[0].date is None and lead.date:
                m[0].date = lead.date
            m[1] = f"{m[1]} {ctx}"
        return [(m[0], m[1]) for m in merged.values()]

    def keep(items):
        return [(l, c) for l, c in items
                if not (l.date and l.date < cutoff) and not _routine_only(c) and _news_result(l, c)]

    survivors = keep(merge(raw))
    for lead, _ctx in survivors:  # resolve wrappers only for leads that passed the filters
        if urlparse(lead.url).hostname in WRAPPER_HOSTS:
            lead.url = resolve_redirects(session, lead.url)
            if not lead.outlet or lead.outlet in WRAPPER_HOSTS:
                lead.outlet = _outlet(lead.url)
        lead.url = strip_tracking(lead.url)
    return [l for l, _ in keep(merge(survivors))], failed


def sweep_topics(topics, now, limit=None):
    """Rotate the bounded sweep across seeds and active topics; no seed is removed."""
    from tr_budget import SWEEP_TOPICS
    limit = SWEEP_TOPICS if limit is None else min(limit, SWEEP_TOPICS)
    topics = list(dict.fromkeys(topics))
    if not topics:
        return []
    start = (int(now.timestamp()) // (6 * 3600) * limit) % len(topics)
    return [topics[(start + i) % len(topics)] for i in range(min(limit, len(topics)))]


def targeted_search(session, queries, now, keys, desk, active=False):
    """Drain six-hour queued searches, unseen first; caches consume no paid slot."""
    import hashlib
    from dataclasses import asdict
    from tr_budget import TARGETED_PER_RUN
    from tr_desk import DeskValueTooLarge, iso
    leads, failed, pending, seen = [], [], [], set()
    queued = {entry['key']: entry['value'] for entry in desk.list('search_queue')}
    cache_values = {}
    for order, query in enumerate(queries):
        query = str(query).strip()[:200]
        if not worth_searching(query):
            continue
        key = 'search:' + hashlib.sha256(query.casefold().strip().encode()).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        cache_values[key] = desk.get('cache', key)
        if cache_values[key] is not None:
            leads.extend(Lead(**lead) for lead in cache_values[key])
            if key in queued:
                desk.delete('search_queue', key)
                del queued[key]
            continue
        item = queued.get(key)
        if item and (item['active'] or not active):
            continue  # Repeated tips keep their original six-hour deadline and queue position.
        if not item:
            item = {'query': query, 'queued_at': iso(now), 'order': order}
        item['active'] = active
        queued[key] = item
        queued_at = datetime.fromisoformat(item['queued_at'].replace('Z', '+00:00'))
        desk.put('search_queue', key, item, expires_at=iso(queued_at + timedelta(hours=6)))
    # A social sweep runs at most once per interval, not on every run. Its remaining work therefore
    # comes from the desk even when this run supplies no fresh queries.
    for key, item in queued.items():
        # The queue survives deploys. Old social captions must not occupy the only paid slot.
        if not worth_searching(item.get('query')):
            desk.delete('search_queue', key)
            continue
        cached = cache_values[key] if key in cache_values else desk.get('cache', key)
        if cached is not None:
            leads.extend(Lead(**lead) for lead in cached)
            desk.delete('search_queue', key)
            continue
        pending.append((desk.get('lastrun', key) or '', item['queued_at'], item['order'], key, item))
    # Stable ordering retains input priority among never-searched queries. Attempt
    # state is saved before HTTP so failed/interrupted searches also rotate.
    pending.sort(key=lambda item: item[:3])
    for _, _, _, key, item in pending[:TARGETED_PER_RUN]:
        # A prior refusal means no request can be sent. Keep the queued tip and its priority.
        if 'scrapecreators' in getattr(session, 'refused', {}):
            failed.append('scrapecreators')
            break
        query = item['query']
        desk.put('lastrun', key, iso(now), expires_at=iso(now + timedelta(days=30)))
        found, errors = find_news(session, [query], now, keys, providers=[('scrapecreators', _scrapecreators)])
        failed.extend(errors)
        if not errors:
            expiry = now + (timedelta(minutes=30) if item['active'] else timedelta(hours=6))
            try:
                desk.put('cache', key, [asdict(lead) for lead in found][:CACHE_LEADS], expires_at=iso(expiry))
            except DeskValueTooLarge:
                pass  # an oversized result is used this run but not cached
            desk.delete('search_queue', key)
        # A failed attempt rotates behind untried tips but remains eligible until its original expiry.
        leads.extend(found)
    return leads, list(dict.fromkeys(failed))
