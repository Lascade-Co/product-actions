"""Exercise the local runner without any credentials or sockets."""
from copy import deepcopy
import json

import pytest
import requests

import tr_eval as runner
from tr_budget import ClaudeError
from tr_testkit import claim_response


CASE = {
    'id': 'test', 'now': '2026-12-13T12:00:00Z', 'description': 'synthetic',
    'sources': [{'url':'https://paper.example.org/news/ferry', 'outlet':'Harbor Ledger',
                 'published':'2026-12-13', 'title':'Ferry grounded near Dover',
                 'text':'Harbor Ledger reports the ferry Aster grounded near Dover on December 13. All passengers are safe.'}],
    'expected': {'count':1, 'statuses':['developing'], 'must_include':['Aster'], 'must_avoid':['explosion']},
}


class Scripted:
    def __init__(self):
        self.calls = []

    def __call__(self, prompt, task):
        self.calls.append({'task': task, 'cached': False, 'model':'fixture'})
        if task == 'grouping':
            assert '2026-12-13' in prompt and 'Ferry grounded' in prompt
            return {'events':[{'lead_ids':[1], 'event_date':'2026-12-13', 'development_date':'2026-12-13',
                              'importance':4, 'title':'Ferry grounded'}]}
        if task == 'agreement':
            return {'agrees':True,'sources':[{'id':1,'origin':'Harbor Ledger','evidence':[1]}], 'new_facts':True}
        if task == 'writing':
            return {'title':'Ferry Aster grounds near Dover', 'event_date':'2026-12-13',
                    'summary':'Harbor Ledger reports the ferry Aster grounded near Dover.',
                    'paragraphs':['Harbor Ledger reports the ferry Aster grounded near Dover.'],
                    'subjects':[{'kind':'keyword','value':'Aster'}], 'social':{'x':'','instagram':'','forum':''}}
        assert task == 'draft'
        return claim_response(prompt)


def test_fixture_runs_real_gates_without_network_or_production_state(monkeypatch):
    monkeypatch.setattr(requests.Session, 'request', lambda *a, **kw: pytest.fail('network'))
    monkeypatch.setenv('TRENDS_PUBLISH_SECRET', 'not-for-eval')
    case = deepcopy(CASE)
    model = Scripted()
    result = runner.evaluate(case, model)
    assert result['outcome'] == 'pass', result
    assert [c['task'] for c in result['calls']] == ['grouping','agreement','writing','draft']
    assert len(result['stories']) == 1 and 'Aster' in result['stories'][0]['contentHtml']
    assert 'not-for-eval' not in json.dumps(result) and case == CASE


def test_model_error_never_scores_as_correct_rejection():
    class Broken(Scripted):
        def __call__(self, prompt, task):
            raise ClaudeError('fixture unavailable')
    result = runner.evaluate(dict(CASE, expected={'count':0}), Broken())
    assert result['outcome'] == 'error' and 'fixture unavailable' in str(result['failed'])


def test_expected_output_is_independent_of_model_verdict():
    case = dict(CASE, expected={'count':1, 'statuses':['confirmed'], 'must_avoid':['Aster'], 'must_include':['Liverpool']})
    result = runner.evaluate(case, Scripted())
    assert result['outcome'] == 'fail' and len(result['mismatches']) == 3
    assert runner.evaluate(dict(CASE, expected={'count':None}), Scripted())['outcome'] == 'review'


def test_phrase_groups_require_one_exact_normalized_alternative_each():
    story = dict(status='developing', title='CAFÉ—Ferry', summary='Near   Dover', contentHtml='<p>12 aboard</p>')
    groups = [['other', 'café ferry'], ['near-DOVER', 'elsewhere']]
    expected = dict(count=1, must_include_any=groups)
    assert runner.mismatches(expected, [story]) == []
    groups.extend([['2 aboard', 'twelve aboard'], ['Dover near', 'near the Dover']])
    errors = runner.mismatches(expected, [story])
    assert len(errors) == 2 and '2 aboard' in errors[0] and 'Dover near' in errors[1]
    expected.update(must_include=['café ferry'], must_avoid=['NEAR   Dover'])
    assert len(runner.mismatches(expected, [story])) == 4


@pytest.mark.parametrize('groups', ['Ferry', ['Ferry'], [[]], [['---']], [[None]]])
def test_invalid_alternative_groups_rejected_before_inference(tmp_path, groups):
    import eval as cli
    path = tmp_path / 'test.json'
    path.write_text(json.dumps(dict(CASE, expected=dict(count=1, must_include_any=groups))))
    with pytest.raises(ValueError, match='must_include_any'):
        cli.load_case(path)


def test_negative_case_cannot_pass_due_to_unrelated_style_rejection():
    class BadStyle(Scripted):
        def __call__(self, prompt, task):
            output = super().__call__(prompt, task)
            if task == 'writing':
                output['summary'] = 'Dover’s harbor closed!'  # Quotes normalize; exclamations still fail.
            return output
    result = runner.evaluate(dict(CASE, expected={'count':0, 'stop_before':'writing'}), BadStyle())
    assert not result['stories'] and result['skipped']
    assert result['outcome'] == 'fail' and 'writing' in str(result['mismatches'])
    agreement = next(s for s in result['stages'] if s['task'] == 'agreement')
    assert agreement['result']['sources'] == [{'id':1,'origin':'Harbor Ledger','evidence':[1]}]


def test_no_grouping_input_not_misreported_as_success():
    case = deepcopy(CASE)
    case['sources'][0]['text'] = ''
    model = Scripted()
    result = runner.evaluate(case, model)
    assert result['outcome'] == 'fail' and not model.calls
    assert '0 passed the link check' in result['log']


def test_correct_count_cannot_hide_wrong_event_or_combined_sources():
    first = {'eventId':'new', 'eventDate':'2026-12-13', 'related':[], 'status':'confirmed', 'title':'A',
             'summary':'', 'contentHtml':'', 'newsSources':[{'url':'a'},{'url':'b'}]}
    expected = {'count':1, 'event_id':'old', 'event_date':'2026-12-11', 'linked_slug':'earlier'}
    assert len(runner.mismatches(expected, [first])) == 3
    second = dict(first, eventId='second', newsSources=[{'url':'c'},{'url':'d'}])
    assert runner.mismatches({'count':2, 'source_groups':[['a','c'],['b','d']]}, [first, second])
    assert not runner.mismatches({'count':2, 'source_groups':[['d','c'],['a','b']]}, [first, second])


def test_replay_cannot_publish_or_fetch_unknown_sources():
    local = runner.LocalSession(CASE)
    with pytest.raises(RuntimeError):
        local.request('POST', runner.ORIGIN + '/api/trends/stories')
    assert local.request('GET','https://unknown.example.org/whatever').status_code == 404


def test_offline_miss_cannot_pass_as_negative_case(tmp_path, monkeypatch):
    from tr_eval_model import EvalModel
    monkeypatch.delenv('ANTHROPIC_AUTH_TOKEN', raising=False)
    model = EvalModel('claude', tmp_path, offline=True)
    result = runner.evaluate(dict(CASE, expected={'count':0}), model)
    assert result['outcome'] == 'error' and result['calls'][0]['error'] == 'offline cache miss'


def test_cost_estimate_uses_known_prices_and_never_claims_unknown_calls_are_free():
    import eval as cli
    call = {'model':'claude-sonnet-5-5','cached':False,'usage':{'prompt_tokens':100,'completion_tokens':20}}
    result = cli.usage([call, {'cached':True}])
    assert result['reported_tokens'] == 120 and result['reference_usd'] == 0.0004
    assert cli.usage([dict(call, model='unpriced')])['reference_usd'] is None


def test_validate_whole_batch_before_any_inference(tmp_path, monkeypatch):
    import eval as cli
    (tmp_path / 'test.json').write_text(json.dumps(CASE))
    (tmp_path / 'wrong.json').write_text(json.dumps(dict(CASE, id='wrong', now='2026-12-13')))
    monkeypatch.setattr(cli, 'EvalModel', lambda *a, **kw: pytest.fail('started inference with bad input'))
    with pytest.raises(SystemExit) as exc:
        cli.main(['--cases-dir',str(tmp_path),'--all','--report',str(tmp_path / 'report.json')])
    assert exc.value.code == 2


def test_command_compares_same_case_and_saves_report(tmp_path, monkeypatch):
    import eval as cli
    (tmp_path / 'test.json').write_text(json.dumps(CASE))
    monkeypatch.setattr(cli, 'EvalModel', lambda *a, **k: Scripted())
    dest = tmp_path / 'report.json'
    assert cli.main(['--cases-dir', str(tmp_path), '--case','test','--compare','claude','codex',
                     '--report', str(dest)]) == 0
    records = json.loads(dest.read_text())['results']
    assert [(r['case'], r['provider'], r['outcome']) for r in records] == [('test','claude','pass'),('test','codex','pass')]
