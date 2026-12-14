from copy import deepcopy

from tr_gates import _gate_style
from tr_typography import normalize_draft
from tr_writer import to_html


def draft():
    return {
        'title': '“Aurora” leaves port',
        'summary': 'The crew’s 42 members left.',
        'paragraphs': ['The ship’s crew left at 9 am.', 'The port called it ‘routine’.'],
        'subjects': [{'kind': 'place', 'value': 'St. John’s', 'id': 'a’b'}],
        'social': {'x': 'Crew’s safe', 'instagram': '“Safe”', 'forum': 'At sea'},
        'event_date': '2026-12-03', 'follow_up_of': 'aurora’s-trip', 'slug': 'port’s-log',
        'event_id': 'event’s-id', 'source_urls': ['https://example.org/it’s'],
    }


def test_normalizes_only_copy_and_clears_real_style_gate():
    original = draft()
    before = deepcopy(original)
    assert 'curly quote' in _gate_style(original)
    result = normalize_draft(original)
    assert result == {
        **before,
        'title': '"Aurora" leaves port',
        'summary': "The crew's 42 members left.",
        'paragraphs': ["The ship's crew left at 9 am.", "The port called it 'routine'."],
        'subjects': [{'kind': 'place', 'value': "St. John's", 'id': 'a’b'}],
        'social': {'x': "Crew's safe", 'instagram': '"Safe"', 'forum': 'At sea'},
    }
    assert _gate_style(result) is None
    assert original == before
    assert normalize_draft(result) == result


def test_preserves_destinations_and_bare_urls_without_rendering_markup():
    url = 'https://www.marineradar.com/trends/ship’s-log?name=“A”&id=21'
    text = f'[“Earlier” report]({url}) and [crew’s notes](/crew’s-log).'
    result = normalize_draft({**draft(), 'paragraphs': [text], 'summary': f'It’s {url} or www.example.org/a’b'})
    assert result['paragraphs'] == [f'''["Earlier" report]({url}) and [crew's notes](/crew’s-log).''']
    assert result['summary'] == f"It's {url} or www.example.org/a’b"
    assert '<a ' not in to_html(result['paragraphs'])


def test_leaves_numbers_ranges_and_other_style_violations_for_the_gate():
    text = '“Aurora” carried 1,250.5 tonnes at 10–12 knots — 3-5 miles away!'
    result = normalize_draft({**draft(), 'paragraphs': [text]})
    assert result['paragraphs'] == ['"Aurora" carried 1,250.5 tonnes at 10–12 knots — 3-5 miles away!']
    assert 'em/en dash' in _gate_style(result)
    assert 'exclamation mark' in _gate_style(result)
