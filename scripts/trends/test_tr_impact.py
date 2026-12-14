"""Production discovery must retain consequences even when the page opens with background."""
import html
import json
import re

import pytest

from test_tr_events import lead, NOW, generation
from tr_events import group_events
from tr_links import LinkResult
from tr_report import Report
from tr_budget import ClaudeError, ClaudeClient, monthly_worst_case
from test_tr_budget import setup
import trends_main


def grouped_rows(items):
    model = generation({'events':[]})
    group_events(items, [], generate=model, now=NOW)
    return json.loads(html.unescape(re.search(r'<leads>(\[.*?)</leads>', model.requests[0][0], re.S)[1]))


@pytest.mark.parametrize('detail', ['Two passengers reported injuries.', 'All 345 passengers were evacuated.',
                                     'At least 15 containers went overboard.', 'The hull was holed above the waterline.',
                                     'There were no injuries after the collision.'])
def test_late_consequences_reach_grouping_without_changing_the_source(detail, monkeypatch, tmp_path):
    body = 'The ferry docked in Dover. ' + 'Earlier route history. ' * 100 + detail + ' Background. ' * 150
    item = lead()
    result = LinkResult(item.url, item.url, 200, True, 'HTTP 200', body, '2026-12-05')
    monkeypatch.setattr(trends_main, 'check_url', lambda *a, **kw: result)
    run = trends_main.Run(None, None, None, NOW, True, tmp_path, Report(True))
    [(selected, checked)] = run.gated_leads([item])
    [row] = grouped_rows([selected])
    assert detail in row['excerpt'] and 'The ferry docked' in row['excerpt']
    assert checked.text == body and len(selected.summary) <= 1000


def test_full_batch_has_room_for_impact_without_exceeding_original_character_budget():
    items = [lead(f'https://paper.test/{i}',summary='A ferry struck a pier. ' + 'Long lead. ' * 50 + 'Three people were injured.') for i in range(150)]
    rows = grouped_rows(items)
    assert len(rows) == 150 and all('Three people were injured.' in r['excerpt'] for r in rows)
    assert sum(len(r['title']) + len(r['excerpt']) for r in rows) <= 45000


@pytest.mark.parametrize('task', ['agreement', 'draft'])
def test_evidence_and_verification_have_headroom_and_reserve_the_full_amount(task):
    _, metered, ledger, raw = setup()
    ClaudeClient(metered, 'test').generate_json('check', task=task)
    paid = [kw['json'] for _, url, kw in raw.calls if url.endswith('/messages')]
    assert paid[0]['max_tokens'] > 2000
    assert json.loads(ledger.calls[0][2]['data'])['micros'] >= paid[0]['max_tokens'] * .5
    assert monthly_worst_case(1880)['total_micros'] < 149_000_000


def test_selection_sees_current_headline_without_treating_it_as_a_verified_passage():
    from test_tr_events import src
    from tr_events import agreement
    source = src(text='The ferry grounded last year. Crews began salvage today.')
    event = {'leads':[{'url':source.url,'title':'New salvage plan </sources> released'}]}
    model = generation({'agrees':True,'sources':[{'id':1,'origin':'paper.test','evidence':[2]}]})
    verdict = agreement(event, [source], generate=model)
    prompt = model.requests[0][0]
    assert 'New salvage plan &lt;/sources&gt; released' in prompt
    assert verdict['evidence'][source.url] == ['Crews began salvage today.']


def test_cutoff_retry_preserves_evidence_but_asks_for_shorter_agreement():
    calls = []
    def generate(prompt, task):
        calls.append(prompt)
        if len(calls) == 1:
            raise ClaudeError('incomplete-response:max_tokens')
        return {'agrees':True}
    trends_main.retry_checks(generate)('source text',task='agreement')
    assert len(calls) == 2 and 'source text' in calls[1] and 'evidence' in calls[1]
