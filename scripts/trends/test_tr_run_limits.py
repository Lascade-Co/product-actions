"""Regression coverage for preview quotas and correction backlog publication caps."""
import copy
import json

import pytest
import trends_main
from tr_testkit import Resp
from test_tr_main import ENV, FIXTURE, NOW, FakeSite, gen, world


def live_posts(site):
    return [json.loads(kw['data']) for method, url, kw in site.calls
            if method == 'POST' and url.endswith('/api/trends/stories')]


def test_dry_claude_counters_are_isolated_but_spend_is_shared(monkeypatch, tmp_path):
    class ClaudeSite(FakeSite):
        def request(self, method, url, **kw):
            if url.startswith('https://api.anthropic.com/'):
                self.calls.append((method, url, kw))
                if url.endswith('/count_tokens'):
                    return Resp(200, {'input_tokens': 20})
                return Resp(200, {'content': [{'type': 'text', 'text': '{"topics":[]}'}],
                                  'usage': {'input_tokens': 20, 'output_tokens': 10}})
            return super().request(method, url, **kw)
    def discovery(session, desk, topics, keys, now, env, index, generate, report):
        assert generate('Suggest topics', task='expansion') == {'topics': []}
        return []
    monkeypatch.setattr(trends_main, 'discover_leads', discovery)
    site = ClaudeSite()
    def run(*args):
        return trends_main.main(['--out', str(tmp_path), *args], session=site, now=NOW,
                                environ={**ENV, 'CLAUDE_API_KEY': 'fixture'}, send=lambda *a, **kw: None)
    key = NOW.strftime('%Y-%m-%d') + ':expansion'
    assert run() == 0
    assert site.desk['dry:calls', key]['value'] == 1
    assert ('calls', key) not in site.desk
    assert run('--live') == 0
    assert site.desk['calls', key]['value'] == 1
    assert site.desk['dry:calls', key]['value'] == 1
    assert len(site.posts('/api/trends/spend/reserve')) == 2
    assert len(site.posts('/api/trends/spend/settle')) == 2
    assert {body['month'] for body in site.bodies('/api/trends/spend/reserve')} == {'2026-12'}


@pytest.mark.parametrize('requested,allowed', [(2, 2), (99, 6)])
def test_pending_corrections_obey_run_cap_and_keep_remaining_jobs(world, requested, allowed):
    site = FakeSite()
    world['leads'] = []
    for i in range(8):
        draft = {**copy.deepcopy(FIXTURE), 'slug': f'correction-{i}', 'eventId': f'evt_{i}',
                 'status': 'confirmed', 'disputed': False}
        draft.pop('publishedAt')
        job = {'event_id': f'evt_{i}', 'draft': draft, 'original_slug': f'original-{i}',
               'created_at': '2026-12-01T10:00:00Z', 'failures': 0}
        site.desk['pending', f'evt_{i}'] = {'value': job, 'expiresAt': None}
    # This completed publication only needs its link PATCH, even after this run reaches its cap.
    completed = copy.deepcopy(site.desk['pending', 'evt_7'])
    completed['value']['draft']['slug'] = 'already-published'
    site.desk['pending', 'completed'] = completed
    site.index_rows = [{**completed['value']['draft'], 'publishedAt': '2026-12-03T10:00:00Z'}]
    assert world['run'](site, gen([]), argv=['--live', '--max-stories', str(requested)]) == 0
    assert len(live_posts(site)) == allowed
    pending = [v['value'] for (ns, key), v in site.desk.items() if ns == 'pending']
    assert len(pending) == 8 - allowed
    assert all(job['failures'] == 0 and 'last_attempt_at' not in job for job in pending)
    assert ('pending', 'completed') not in site.desk
    assert any(method == 'PATCH' and json.loads(kw['data']).get('correctedBy') == 'already-published'
               for method, url, kw in site.calls)
    assert not any('pending for 3 days' in sent[2] for sent in world['sent'])
