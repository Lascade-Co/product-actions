"""Mechanical fixes to reader-facing copy, before the normal Trends gates."""
import re


_TRANSLATION = str.maketrans({
    '‘': "'", '’': "'", '“': '"', '”': '"',
    ' ': ' ', ' ': ' ', ' ': ' ',
})
# Keep destinations opaque, even for links the gate will reject. Anchors are prose.
_PROTECTED = re.compile(r'(\]\([^)]*\)|(?:https?://|www\.)\S+)', re.I)


def normalize_text(text: str) -> str:
    parts = _PROTECTED.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = parts[i].translate(_TRANSLATION)
    return ''.join(parts)


def normalize_draft(draft: dict) -> dict:
    """Return a cleaned writer draft with straight quotes and ordinary spaces."""
    return {
        **draft,
        'title': normalize_text(draft['title']),
        'summary': normalize_text(draft['summary']),
        'paragraphs': [normalize_text(p) for p in draft['paragraphs']],
        'social': {key: normalize_text(text) for key, text in draft['social'].items()},
        'subjects': [{**s, 'value': normalize_text(s['value'])} for s in draft['subjects']],
    }
