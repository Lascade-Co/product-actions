"""Bounded last30days ScrapeCreators search calls; social only triggers news search.

Source protocol reference: marineradar-trends/vendor/last30days/scripts/lib/
reddit.py:_global_search, tiktok.py:search_tiktok, instagram.py:search_instagram,
youtube_yt.py:_sc_youtube_search. No credential discovery, query expansion,
transcripts, comments, pagination or profile enrichment from that engine runs.
"""
from datetime import datetime, timedelta, timezone
from tr_budget import SOCIAL_INTERVAL_HOURS, SOCIAL_TOPICS
from tr_news import _post_json, _search_rows, ProviderError, WINDOW_HOURS, worth_searching

SOURCES = (
    ('reddit', '/v1/reddit/search', {'sort': 'new', 'timeframe': 'month'}, ('posts', 'data')),
    ('tiktok', '/v1/tiktok/search/keyword', {'sort_by': 'relevance'}, ('search_item_list', 'data')),
    ('instagram', '/v2/instagram/reels/search', {}, ('reels', 'items', 'data')),
    ('youtube', '/v1/youtube/search', {}, ('videos', 'data', 'items')),
)


def _time(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc)
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def discover(session, topics, now, key, slot=None):
    """`slot` is the sweep's scheduled time (default `now`); it picks the rotating topic."""
    if not key:
        return [], ['social: no key']
    topics = list(dict.fromkeys(topics))
    if not topics:
        return [], []
    offset = int((slot or now).timestamp()) // (SOCIAL_INTERVAL_HOURS * 3600) % len(topics)
    selected = [topics[(offset + i) % len(topics)][:200] for i in range(min(SOCIAL_TOPICS, len(topics)))]
    if 'scrapecreators' in getattr(session, 'refused', {}):
        return [], ['scrapecreators']
    queries, failed = [], []
    for topic in selected:
        for source, path, params, fields in SOURCES:
            try:
                payload = _post_json(session, 'https://api.scrapecreators.com' + path, method='get',
                                     headers={'x-api-key': key}, params={'query': topic, **params})
                rows = _search_rows(payload, fields)
                for row in rows[:20]:
                    if not isinstance(row, dict):
                        continue
                    row = row.get('aweme_info') or row
                    caption = row.get('caption') or ''
                    if isinstance(caption, dict):
                        caption = caption.get('text', '')
                    title = row.get('title') or row.get('desc') or caption
                    published = _time(row.get('created_at') or row.get('created_utc') or row.get('create_time') or
                                      row.get('taken_at') or row.get('publishedTime') or row.get('published_at'))
                    if published and not now - timedelta(hours=WINDOW_HOURS) <= published <= now:
                        continue
                    if isinstance(title, str) and worth_searching(title.strip()[:200]):
                        queries.append(title.strip()[:200])
            except (ProviderError, ValueError, TypeError, AttributeError) as e:
                reason = str(e) if isinstance(e, ProviderError) else type(e).__name__
                print(f'[tr_social] {source}: {reason}')
                if 'scrapecreators' in getattr(session, 'refused', {}):
                    return list(dict.fromkeys(queries)), list(dict.fromkeys([*failed, 'scrapecreators']))
                failed.append(source)
    # These are query strings, never Lead/source records, so cannot pass publish gates.
    return list(dict.fromkeys(queries)), list(dict.fromkeys(failed))
