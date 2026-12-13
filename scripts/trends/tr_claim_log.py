"""Bounded claim-check diagnostics for sealed stdout only."""
import json
import re
from itertools import islice
from urllib.parse import urlsplit

from tr_writer import SOURCE_CHARS


_PRIVATE = re.compile(
    r'(?i)(?:\w+://|//|www\.|\b[\w.-]+\.[a-z]{2,}/|\?\S|\b(?:bearer|basic)\s+'
    r'|\b[\w-]*(?:token|secret|password|api[_-]?key|signature)\s*[:=]\s*|\b[\w-]{32,})\S*')
_WORD = re.compile(r'\b(?:\d+|\w{4,})\b')
_IGNORE = set('title summary paragraphs source sources draft unsupported claim says that this with from redacted'.split())


def _clean(text):
    text = ''.join(c if c.isprintable() else ' ' for c in text)
    text = _PRIVATE.sub('[redacted]', text)
    return ' '.join(re.sub(r':{2,}|##\[', ' ', text).split())


def _short(text):
    # Bound the serialized size even for quotes, backslashes and multibyte text.
    text = text[:200]
    while len(json.dumps(text, ensure_ascii=False).encode()) > 400:
        text = text[:-20]
    return text


def _identifier(index, source):
    try:
        host = urlsplit(source.final_url or source.url).hostname or ''
    except ValueError:
        host = ''
    return f'{index}:{host[:60]}' if re.fullmatch(r'[a-z0-9.-]+', host) else str(index)


def _terms(text):
    return set(_WORD.findall(text.lower())) - _IGNORE


def _match(issue, pages):
    # Overlap windows so a claim near a boundary still has context on both sides.
    terms = _terms(issue)
    best, evidence = 0, None
    for index, page in enumerate(pages, 1):
        for start in range(0, len(page), 90):
            snippet = _short(page[start:start + 180])
            score = len(terms & _terms(snippet))
            if score > best:
                best = score
                evidence = {'source': index, 'snippet': snippet}
    return evidence


def log_rejection(draft, sources, verdict, attempt):
    """Log one JSON line. Evidence matches unsupported by position; sources are one-based."""
    sources = list(islice(sources, 6))
    pages = [_clean(source.text[:SOURCE_CHARS]) for source in sources]
    issues = verdict.get('unsupported')
    if not isinstance(issues, list):
        issues = []
    valid = (s for s in issues if isinstance(s, str) and s.strip())
    reasons = [_short(_clean(s)) for s in islice(valid, 3)]
    print(json.dumps({
        'event': 'claim_rejection', 'attempt': attempt, 'title': _short(_clean(draft['title'])),
        'unsupported': reasons,
        'sources': [_identifier(i, source) for i, source in enumerate(sources, 1)],
        'evidence': [_match(reason, pages) for reason in reasons],
    }, ensure_ascii=False))
