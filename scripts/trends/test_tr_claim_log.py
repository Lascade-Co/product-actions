import json

from tr_claim_log import log_rejection
from tr_links import LinkResult


def source(text, url='https://wire.test/article'):
    return LinkResult(url, '', 200, True, '', text)


def record(capsys, title, sources, reasons):
    log_rejection({'title': title, 'paragraphs': ['private-body']}, sources,
                  {'supported': False, 'unsupported': reasons, 'extra': 'private-context'}, 2)
    line = capsys.readouterr().out
    assert len(line.splitlines()) == 1
    assert len(line.encode()) <= 4096
    assert 'private-' not in line
    return json.loads(line)


def test_matches_each_issue_to_a_local_passage_not_the_page_lead(capsys):
    reasons = ['title: 10 dead, but 10 missing', 'summary: Rotterdam not Antwerp']
    a = source('Rotterdam was the port of departure.')
    b = source('private-lead ' + 'shipping news ' * 60 + '2 dead and 10 missing. ' + 'weather ' * 80)
    b.final_url = 'https://coast.test/update'
    data = record(capsys, 'Ship lost', [a, b], reasons)
    assert data['title'] == 'Ship lost' and data['attempt'] == 2
    assert data['unsupported'] == reasons
    assert data['sources'] == ['1:wire.test', '2:coast.test']
    first, second = data['evidence']
    assert first['source'] == 2 and '2 dead and 10 missing' in first['snippet']
    assert second['source'] == 1 and 'Rotterdam' in second['snippet']


def test_sanitizes_all_untrusted_text_before_printing(capsys):
    url = 'https://user:private-pass@wire.test/private-path?key=private-query'
    attack = '\r\n::error::\x1b\x00##[warning]  ' + url + ' ?sig=private-sig Bearer private-token'
    data = record(capsys, 'Fire' + attack, [source('Fire' + attack, url)], ['Fire' + attack])
    assert 'Fire' in data['evidence'][0]['snippet']
    for value in (data['title'], data['unsupported'][0], data['evidence'][0]['snippet']):
        assert value.isprintable()
        assert not any(marker in value for marker in ('::', '##[', 'https:', '?', 'user:'))


def test_no_irrelevant_fallback_or_dump_of_malformed_issues(capsys):
    data = record(capsys, 'Ship lost', [source('private-page')],
                  [{'other': 'private-object'}, 'No attribution for casualties'])
    assert data['unsupported'] == ['No attribution for casualties']
    assert data['evidence'] == [None]


def test_large_unicode_inputs_still_produce_bounded_json(capsys):
    text = 'Fire ' + '船 "\\' * 2000
    data = record(capsys, text, [source(text)] * 30, [text] * 100)
    assert data['unsupported'] and data['evidence'][0]['snippet'].startswith('Fire')
