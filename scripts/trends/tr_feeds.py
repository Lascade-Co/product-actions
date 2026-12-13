"""Free RSS/Atom and official-page discovery; event persistence owns seen writes."""
import hashlib
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import requests

from tr_links import BROWSER_UA

LOG = logging.getLogger(__name__)


def timestamp(value):
    if not value or not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            result = parsedate_to_datetime(value)
        except (ValueError, TypeError):
            for fmt in ("%B %d, %Y", "%d %b %Y", "%d %B %Y"):
                try:
                    return datetime.strptime(value.strip(), fmt).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
            return None
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _date(value):
    parsed = timestamp(value)
    if not parsed:
        return None
    # Date-only sources remain date-only: do not fabricate time-to-live data.
    return iso(parsed) if re.search(r"\d{1,2}:\d{2}", value) else parsed.date().isoformat()


def _xml_items(content):
    root = ET.fromstring(content)
    if root.tag.split("}")[-1].lower() not in ("rss", "feed", "rdf"):
        raise ET.ParseError("unsupported feed document")
    for entry in root.iter():
        if entry.tag.split("}")[-1] not in ("item", "entry"):
            continue
        values = {}
        for child in entry:
            tag = child.tag.split("}")[-1]
            value = "".join(child.itertext()).strip()
            if tag == "link":
                if child.get("rel", "alternate") == "alternate":
                    values["url"] = child.get("href") or value
            else:
                values[tag] = value
        yield {"item_id": values.get("guid") or values.get("id") or values.get("url"),
               "title": values.get("title", ""), "url": values.get("url", ""),
               "published_at": values.get("pubDate") or values.get("published") or values.get("date"),
               "updated": values.get("updated") or values.get("modified"),
               "summary": values.get("description") or values.get("summary", "")}


def _printed_date(container, numeric_format):
    # UK and US listings use opposite month/day orders. Require a single
    # unambiguous date in this product or selected table cell.
    dates = re.findall(r"\b\d{1,2}(?:/\d{1,2}/| [A-Za-z]{3,9} )\d{4}\b", container.get_text(" ", strip=True))
    if len(dates) != 1:
        return None
    if "/" not in dates[0]:
        return _date(dates[0])
    try:
        return datetime.strptime(dates[0], numeric_format).date().isoformat()
    except ValueError:
        return None


def _page_items(content, feed):
    soup = BeautifulSoup(content, "html.parser")
    for anchor in soup.select(feed.get("item_selector", "article a[href], .views-row a[href], a[href*='.pdf']")):
        url = urljoin(feed["url"], anchor.get("href", ""))
        container = anchor.find_parent(["article", "li", "tr"]) or anchor.parent
        if feed.get("date_column"):
            # MARAD also lists an expiration date; never treat it as a new advisory.
            table = anchor.find_parent("table")
            headers = [th.get_text(" ", strip=True).lower() for th in table.select("th")] if table else []
            cells = container.find_all("td", recursive=False)
            column = feed["date_column"].lower()
            if column not in headers or headers.index(column) >= len(cells):
                continue
            container = cells[headers.index(column)]
        date = container.find("time") if container else None
        published = (date.get("datetime") or date.get_text(" ", strip=True)) if date else None
        if not published and container:
            meta = container.select_one(feed.get("date_selector", "[datetime], [data-published], .date, .date-display-single"))
            if meta:
                published = meta.get("datetime") or meta.get("data-published") or meta.get_text(" ", strip=True)
        # Official PDF products encode their issue date in the filename.
        if not timestamp(published) and not feed.get("date_column"):
            match = re.search(r"/(20\d{2})(\d{2})(\d{2})[-_]", urlparse(url).path)
            published = "-".join(match.groups()) if match else None
        if feed.get("date_format") and not timestamp(published):
            published = _printed_date(container, feed["date_format"])
        yield {"item_id": url, "url": url, "title": anchor.get_text(" ", strip=True),
               "published_at": published, "updated": None, "summary": ""}



def is_official_url(url, feeds):
    """Authority follows an HTTPS destination, never a feed's outbound links.

    Feed configuration is trusted local data. An official feed authorizes its own
    host and explicitly listed `allowed_hosts` (for verified official mirrors).
    Call again with a source check's final URL after following redirects.
    """
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if parsed.scheme != "https" or not host or parsed.username or parsed.password:
            return False
    except (ValueError, TypeError):
        return False
    for feed in feeds:
        if not feed.get("official"):
            continue
        authority = (urlparse(feed["url"]).hostname or "").lower().removeprefix("www.")
        allowed = [name.lower().removeprefix("www.") for name in feed.get("allowed_hosts", [])]
        if feed.get("official_path"):
            # Shared bulletin hosts are not authorities outside this exact account.
            if parsed.netloc.lower() == authority and not parsed.params and re.fullmatch(feed["official_path"], parsed.path):
                return True
        else:
            allowed.append(authority)
        if any(domain and (host == domain or host.endswith("." + domain)) for domain in allowed):
            return True
    return False


def parse_feed(content, feed, now, *, on_failure=None):
    """Parse leads fresh within six hours of the newer publish/update time."""
    try:
        items = list(_page_items(content, feed) if feed.get("kind") == "page" else _xml_items(content))
    except ET.ParseError:
        if on_failure:
            on_failure("invalid feed response")
        return []
    if feed.get("kind") == "page" and not items and on_failure:
        on_failure("no readable items")
    leads = []
    urls = set()
    for item in items:
        published, updated = _date(item["published_at"]), _date(item["updated"])
        dates = [d for d in (timestamp(published), timestamp(updated)) if d]
        if not dates:
            continue
        newest = max(dates)
        date_only = all(not value or len(value) == 10 for value in (published, updated))
        # Date-only current-day leads have unknown times, not midnight timestamps.
        # Accept as sources; measures exclude them from time-to-live.
        if date_only:
            if newest.date() != now.date():
                continue
        elif not timedelta(0) <= now - newest <= timedelta(hours=6):
            continue
        url = urljoin(feed["url"], item["url"])
        if urlparse(url).scheme not in ("http", "https") or url in urls or not item["title"]:
            continue
        urls.add(url)
        identity = str(item["item_id"] or url)
        leads.append({**item, "url": url, "source": url, "item_id": identity,
                      "seen_key": hashlib.sha256(f'{feed["url"]}\n{identity}'.encode()).hexdigest(),
                      "published_at": published, "published": published, "updated": updated,
                      "development_date": max(dates).date().isoformat(),
                      "first_seen": iso(now), "outlet": feed["name"],
                      "official": is_official_url(url, [feed]), "provider": "feed",
                      "tip": bool(feed.get("tips_only"))})
    return leads


def discover(session, feeds, desk, now, *, on_failure=None):
    """Fetch every configured feed. Failed sources do not suppress healthy feeds."""
    leads = []
    for feed in feeds:
        def failed(reason):
            name = " ".join(str(feed["name"]).split())[:80]
            LOG.warning("Feed %s unavailable (%s)", name, reason)
            if on_failure:
                label = "Official feed" if feed.get("official") else "Feed"
                on_failure(f"{label} {name} unavailable ({reason}).")

        try:
            response = session.get(feed["url"], headers={"User-Agent": BROWSER_UA}, timeout=20)
            if response.status_code != 200:
                failed(f"HTTP {response.status_code}")
                continue
            if not response.text.strip():
                failed("empty response")
                continue
            for lead in parse_feed(response.text, feed, now, on_failure=failed):
                seen = desk.get("seen", lead["seen_key"])
                newest = iso(max(timestamp(v) for v in (lead.get("updated"), lead.get("published_at")) if timestamp(v)))
                if seen:
                    if not timestamp(newest) or timestamp(newest) <= timestamp(seen["updated"]):
                        continue
                    lead["first_seen"] = seen.get("first_seen", lead["first_seen"])
                leads.append(lead)
        except requests.RequestException:
            failed("request failed")
    return leads


def mark_seen(desk, lead, now):
    """Call only AFTER this lead's event has been durably written."""
    if lead.get("seen_key"):
        dates = [timestamp(v) for v in (lead.get("updated"), lead.get("published_at")) if timestamp(v)]
        desk.put("seen", lead["seen_key"], {"updated": iso(max(dates)), "first_seen": lead["first_seen"]},
                 expires_at=iso(now + timedelta(days=7)))
