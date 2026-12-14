from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tr_links import LinkResult
from tr_testkit import claim_checker

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def src(url='https://a.com/news', text='Aurora grounded on December 4. Two crew injured.', published='2026-12-05'):
    return LinkResult(url, url, 200, True, '', text, published)


def lead(url='https://a.com/news', **kw):
    return SimpleNamespace(url=url, title='Aurora grounded', outlet='A', date='2026-12-05',
                           published_at='2026-12-05T11:00:00Z', first_seen='2026-12-05T11:01:00Z',
                           provider='feed', topic='', **kw)


def generation(payload):
    def call(prompt, **kw):
        call.requests.append((prompt, kw))
        return payload
    call.requests = []
    return call


def agreement_generation(payload):
    return generation({**payload, 'sources': [{'evidence': [1], **row} for row in payload['sources']]})


class Memory:
    def __init__(self):
        self.rows = {}
        self.fail_seen = False
        self.dry = False
    def get(self, ns, key, default=None):
        return self.rows.get((ns, key), default)
    def put(self, ns, key, value, expires_at=None):
        if ns == 'seen' and self.fail_seen:
            raise RuntimeError('interrupted')
        self.rows[ns, key] = value
    def list(self, ns):
        return [{'key': key, 'value': val, 'expiresAt': None} for (space, key), val in self.rows.items() if space == ns]
    def delete(self, ns, key):
        self.rows.pop((ns, key), None)


def test_publish_rules_require_sources_and_independent_origins():
    from tr_events import publication_rule
    event = {'importance': 3, 'official_urls': ['https://a.com/news']}
    assert publication_rule(event, [src()], {'agrees': True, 'independent': 1}) == 'confirmed'
    event['official_urls'] = []
    assert publication_rule(event, [src()], {'agrees': True, 'independent': 1}) == 'developing'
    assert publication_rule(event, [], {'agrees': True, 'independent': 1}) is None
    sources = [src(), src('https://b.com/news')]
    assert publication_rule(event, sources, {'agrees': True, 'independent': 1}) == 'developing'
    assert publication_rule(event, sources, {'agrees': True, 'independent': 2}) == 'confirmed'
    assert publication_rule(event, sources, {'agrees': False, 'independent': 2}) == 'developing'
    assert publication_rule({'importance': 2}, sources, {'agrees': True, 'independent': 2}) is None


def test_group_reuses_index_event_after_desk_expiry_and_rejects_invalid_dates():
    from tr_events import group_events
    index = [{'slug': 'aurora-grounding', 'eventId': 'evt_original', 'title': 'Aurora grounded',
              'eventDate': '2026-11-25', 'publishedAt': '2026-11-26T10:00:00Z', 'summary': 'Aurora grounded.'}]
    gen = generation({'events': [{'lead_ids': [1], 'event_date': '2026-11-25', 'development_date': '2026-12-05',
                                 'follow_up_of': 'aurora-grounding', 'importance': 4, 'new_development': 'refloated'}]})
    events = group_events([lead()], index, generate=gen, now=NOW)
    assert len(events) == 1 and events[0]['event_id'] == 'evt_original'
    assert events[0]['published_claims'] == 'Aurora grounded.'
    assert gen.requests[0][1]['task'] == 'grouping'
    for invalid in ['2026-12-06', '2026-11-24', '2026-02-30']:
        gen = generation({'events': [{'lead_ids': [1], 'event_date': '2026-11-25', 'development_date': invalid,
                                     'importance': 4}]})
        assert group_events([lead()], [], generate=gen, now=NOW) == []


def test_first_report_may_arrive_day_after_incident():
    from tr_events import group_events
    gen = generation({'events': [{'lead_ids': [1], 'event_date': '2026-12-04', 'development_date': '2026-12-05',
                                 'importance': 3}]})
    assert group_events([lead()], [], generate=gen, now=NOW)[0]['development_date'] == '2026-12-05'


def test_group_no_leads_makes_no_model_call():
    from tr_events import group_events
    assert group_events([], [], generate=lambda *a, **kw: pytest.fail('paid call'), now=NOW) == []


def test_event_persisted_before_seen_survives_interruption():
    from tr_events import persist_event
    desk = Memory()
    desk.fail_seen = True
    event = {'event_id': 'evt_a', 'lead_urls': ['https://a.com/news']}
    with pytest.raises(RuntimeError):
        persist_event(desk, event, [lead()], NOW)
    assert desk.get('event', 'evt_a') is not None
    assert not desk.list('seen')
    desk.fail_seen = False
    persist_event(desk, event, [lead()], NOW)
    assert len(desk.list('seen')) == 1


def test_agreement_counts_shared_reuters_as_one_origin_and_detects_conflict():
    from tr_events import agreement
    gen = agreement_generation({'agrees': False, 'new_facts': True, 'claims': '2 dead versus 10 dead',
                      'sources': [{'url': 'https://a.com/news', 'outlet': 'A', 'origin': 'Reuters'},
                                  {'url': 'https://b.com/news', 'outlet': 'B', 'origin': 'reuters'}],
                      'conflicts': [{'outlet': 'A', 'claim': '2 dead'}, {'outlet': 'B', 'claim': '10 dead'}]})
    verdict = agreement({}, [src(), src('https://b.com/news')], '2 dead', generate=gen)
    assert verdict['agrees'] is False and verdict['independent'] == 1
    assert verdict['required_attributions'] == ['A', 'B']
    assert gen.requests[0][1]['task'] == 'agreement'


def test_agreement_short_ids_restore_canonical_urls_and_outlets_without_echoing_long_urls():
    import json
    from tr_events import agreement
    urls = [f'https://source{i}.com/' + 'x' * 1500 for i in range(1, 7)]
    event = {'sources': [{'url': url, 'outlet': f'News {i}'} for i, url in enumerate(urls, 1)]}
    gen = agreement_generation({'agrees': False, 'sources': [{'id': i, 'origin': 'Reuters'} for i in range(6, 0, -1)]})
    result = agreement(event, [src(url) for url in urls], generate=gen)
    prompt = gen.requests[0][0]
    rows = json.loads(prompt.split('<sources>')[1].split('</sources>')[0])
    assert [(r['id'], r['url']) for r in rows] == list(enumerate(urls, 1))
    assert '"id":1' in prompt.split('<published>')[0] and '"url"' not in prompt.split('<published>')[0]
    assert result['independent'] == 1
    assert result['required_attributions'] == [f'News {i}' for i in range(6, 0, -1)]
    assert result['sources'] == [{'url': urls[i-1], 'outlet': f'News {i}', 'origin': 'reuters'}
                                 for i in range(6, 0, -1)]


@pytest.mark.parametrize('row', [{'id': True}, {'id': 0}, {'id': 2}, {'id': 1, 'url': 'https://wrong.com'},
                                 {'id': 1, 'origin': ''}])
def test_agreement_rejects_bad_source_ids_or_missing_origin(row):
    from tr_events import agreement
    with pytest.raises(ValueError):
        agreement({}, [src()], generate=agreement_generation({'agrees': True, 'sources': [{'origin': 'Reuters', **row}]}))


def test_recheck_changed_text_retains_earlier_evidence_and_seen_change_date():
    from tr_events import recheck_sources
    event = {'event_id': 'evt_a', 'event_date': '2026-11-27', 'created_at': '2026-12-04T11:00:00Z',
             'sources': [{'url': 'https://a.com/news', 'outlet': 'A', 'text': 'Aurora: 10 dead.',
                          'published': '2026-11-27', 'checked_at': '2026-12-05T09:00:00Z'}]}
    updated, leads = recheck_sources(event, lambda url: src(text='Aurora: 2 dead.', published='2026-11-27'), NOW)
    assert len(leads) == 1 and leads[0].date == '2026-12-05'
    assert leads[0].development_date == '2026-12-05'
    assert updated['sources'][0]['versions'][0]['text'] == 'Aurora: 10 dead.'
    assert updated['sources'][0]['text'] == 'Aurora: 2 dead.'
    updated['pending_leads'] = []  # The main run clears this only after processing the event.
    unchanged, leads = recheck_sources(updated, lambda url: pytest.fail('not due'), NOW)
    assert leads == []


def test_pending_resumes_before_publish_and_after_publish_without_duplicate():
    from tr_events import queue_correction, resume_pending
    desk = Memory()
    draft = {'slug': 'aurora-correction', 'eventId': 'evt_a'}
    queue_correction(desk, {'event_id': 'evt_a'}, draft, 'aurora-original', NOW)
    published, patches = [], []
    def publish(d):
        published.append(d)
        return {'slug': d['slug'], 'publishedAt': '2026-12-05T12:05:00Z'}
    def fail_patch(slug, body):
        raise RuntimeError('interrupted')
    resume_pending(desk, [], publish, fail_patch, NOW)
    assert len(published) == 1 and desk.list('pending')
    resume_pending(desk, [{'slug': 'aurora-correction', 'eventId': 'evt_a'}], publish,
                   lambda slug, body: patches.append((slug, body)), NOW)
    assert len(published) == 1 and patches == [('aurora-original', {'disputed': True, 'correctedBy': 'aurora-correction'})]
    assert desk.list('pending') == []


def test_pending_dry_run_never_patches_live_story():
    from tr_events import queue_correction, resume_pending
    desk = Memory()
    desk.dry = True
    queue_correction(desk, {'event_id': 'evt_a'}, {'slug': 'new'}, 'old', NOW)
    resume_pending(desk, [], lambda d: {'slug': 'new'}, lambda *a: pytest.fail('live patch'), NOW)
    assert desk.list('pending') == []


def test_feed_seen_key_is_used_for_reprocessing_updates():
    from tr_events import persist_event
    desk = Memory()
    item = {'url': 'https://a.com/news', 'seen_key': 'feed:a:item99', 'updated': '2026-12-05T11:30:00Z'}
    persist_event(desk, {'event_id': 'evt_one', 'lead_urls': [item['url']]}, [item], NOW)
    assert desk.get('seen', 'feed:a:item99')['updated'] == '2026-12-05T11:30:00Z'


def test_agreement_includes_original_source_names_and_prior_versions():
    from tr_events import agreement
    event = {'sources': [{'url': 'https://a.com/news', 'outlet': 'Trade News',
                         'versions': [{'text': 'Earlier version: Aurora 10 dead.'}]}]}
    gen = agreement_generation({'agrees': False, 'sources': [{'url': 'https://a.com/news', 'outlet': 'Trade News',
                                                   'origin': 'Reuters.com'},
                                                  {'url': 'https://b.com/news', 'outlet': 'B', 'origin': 'Reuters'}]})
    result = agreement(event, [src(), src('https://b.com/news')], generate=gen)
    assert result['independent'] == 1
    assert 'Earlier version: Aurora 10 dead.' in gen.requests[0][0]
    assert 'Trade News' in gen.requests[0][0]


def test_writer_receives_verdict_and_draft_checker_rejects_casualty_swap():
    from tr_writer import write, check_draft
    model_draft = {'title': 'Aurora casualty report', 'summary': 'Reports differ on Aurora.',
                   'paragraphs': ['A reports 10 dead on Aurora.'], 'event_date': '2026-12-04',
                   'subjects': [{'kind': 'keyword', 'value': 'Aurora'}], 'social': {'x': '', 'instagram': '', 'forum': ''}}
    gen = generation(model_draft)
    verdict = {'agrees': False, 'required_attributions': ['A', 'B'], 'conflicts': ['2 dead versus 10 missing']}
    result = write({'event_date': '2026-12-04'}, [src(text='Aurora: 2 dead and 10 missing.')], [],
                   generate=gen, agreement_verdict=verdict, published_claims='Aurora grounded.')
    assert gen.requests[0][1]['task'] == 'writing'
    assert '2 dead versus 10 missing' in gen.requests[0][0] and 'Aurora grounded.' in gen.requests[0][0]
    check = claim_checker('10 dead: source says 2 dead and 10 missing')
    assessed = check_draft(result, [src(text='Aurora: 2 dead and 10 missing.')], verdict, generate=check)
    assert assessed['supported'] is False and check.requests[0][1]['task'] == 'draft'


def test_recheck_change_remains_replayable_after_snapshot_write():
    from tr_events import recheck_sources
    event = {'event_id': 'evt_a', 'created_at': '2026-12-04T10:00:00Z',
             'sources': [{'url': 'https://a.com/news', 'outlet': 'A', 'text': 'Aurora: 10 dead.',
                          'published': '2026-12-04', 'checked_at': '2026-12-05T09:00:00Z'}]}
    saved, leads = recheck_sources(event, lambda u: src(text='Aurora: 2 dead.'), NOW)
    assert saved['pending_leads'][0]['development_date'] == '2026-12-05'
    _, replayed = recheck_sources(saved, lambda u: pytest.fail('not due'), NOW)
    assert len(replayed) == 1 and replayed[0].event_id == 'evt_a'


def test_group_from_index_preserves_source_urls_and_original_incident_date():
    from tr_events import group_events
    index = [{'slug': 'old', 'eventId': 'evt_old', 'eventDate': '2026-11-25', 'title': 'Aurora grounded',
              'sourceUrls': ['https://a.com/old'], 'publishedAt': '2026-11-25T10:00:00Z'}]
    gen = generation({'events': [{'lead_ids': [1], 'event_id': 'evt_old', 'event_date': '2026-12-05',
                                 'development_date': '2026-12-05', 'importance': 3, 'new_development': 'refloated'}]})
    event = group_events([lead()], index, generate=gen, now=NOW)[0]
    assert event['event_date'] == '2026-11-25'
    assert event['prior_source_urls'] == ['https://a.com/old']


def test_draft_check_reads_last_claim_in_long_draft():
    from tr_writer import check_draft
    draft = {'paragraphs': ['Aurora remains afloat. ' * 350, 'A reports 999 crew dead.']}
    gen = claim_checker('999 crew dead')
    result = check_draft(draft, [src()], {'agrees': True}, generate=gen)
    assert result['supported'] is False
    assert '999 crew dead' in gen.requests[0][0]


def test_seen_uses_newest_publication_or_update_timestamp():
    from tr_events import persist_event
    desk = Memory()
    item = {'url': 'https://a.com/news', 'seen_key': 'feed:99', 'updated': '2026-12-05T10:00:00Z',
            'published_at': '2026-12-05T11:00:00Z'}
    persist_event(desk, {'event_id': 'evt_one', 'lead_urls': [item['url']]}, [item], NOW)
    assert desk.get('seen', 'feed:99')['updated'] == '2026-12-05T11:00:00Z'


def test_source_change_after_writer_excerpt_is_still_detected():
    from tr_events import source_snapshot, recheck_sources
    old = src(text='Aurora underway. ' * 600 + 'Original closing note.')
    snapshot = source_snapshot(old, 'A', NOW)
    event = {'event_id': 'evt_tail', 'created_at': '2026-12-04T10:00:00Z', 'sources': [snapshot]}
    changed = src(text='Aurora underway. ' * 600 + 'Correction: Aurora disabled.')
    later = NOW.replace(hour=15)
    updated, leads = recheck_sources(event, lambda u: changed, later)
    assert len(leads) == 1
    assert updated['sources'][0]['hash'] != snapshot['hash']


def test_group_keeps_new_development_in_six_source_window_and_index_url_dicts():
    from tr_events import group_events
    previous = {'event_id': 'evt_a', 'event_date': '2026-12-04',
                'lead_urls': [f'https://old{i}.com/news' for i in range(6)]}
    gen = generation({'events': [{'lead_ids': [1], 'event_id': 'evt_a', 'event_date': '2026-12-04',
                                 'development_date': '2026-12-05', 'importance': 3}]})
    result = group_events([lead()], [], [previous], generate=gen, now=NOW)[0]
    assert result['lead_urls'][0] == 'https://a.com/news'
    row = {'eventId': 'evt_a', 'eventDate': '2026-12-04', 'sourceUrls': [{'url': 'https://old.com/news'}]}
    result = group_events([lead()], [row], generate=gen, now=NOW)[0]
    assert result['prior_source_urls'] == ['https://old.com/news']
    assert result['lead_urls'] == ['https://a.com/news', 'https://old.com/news']


def test_pending_never_links_unrelated_slug_collision_as_correction():
    from tr_events import queue_correction, resume_pending
    desk, patches = Memory(), []
    queue_correction(desk, {'event_id': 'evt_a'}, {'slug': 'collision'}, 'original', NOW)
    result = resume_pending(desk, [{'slug': 'collision', 'eventId': 'evt_unrelated'}],
                            lambda payload: pytest.fail('must not overwrite existing story'),
                            lambda slug, body: patches.append(body), NOW)
    assert patches == [] and result[0]['ok'] is False
    assert desk.list('pending')


def test_agreement_returns_stored_earlier_evidence_for_draft_checks():
    from tr_events import agreement
    event = {'sources': [{'url': 'https://a.com/news', 'outlet': 'A',
                         'versions': [{'text': 'A earlier reported Aurora: 10 dead.'}]}]}
    result = agreement(event, [src(text='A corrects Aurora: 2 dead.')], generate=agreement_generation({
        'agrees': False, 'sources': [{'url': 'https://a.com/news', 'outlet': 'A', 'origin': 'A'}]}))
    assert result['earlier_versions'][0]['text'] == 'A earlier reported Aurora: 10 dead.'


def test_writer_and_draft_check_do_not_truncate_last_conflict_or_earlier_evidence():
    from tr_writer import write, check_draft
    verdict = {'agrees': False, 'earlier_versions': [{'text': 'Earlier source evidence. ' * 300}],
               'required_attributions': ['Last Outlet'], 'conflicts': ['Last Outlet reports Aurora 2 dead.']}
    draft = {'title': 'Aurora update', 'summary': 'Reports differ.', 'paragraphs': ['Last Outlet reports Aurora 2 dead.'],
             'event_date': '2026-12-04', 'subjects': [], 'social': {'x': '', 'instagram': '', 'forum': ''}}
    writer = generation(draft)
    write({'event_date': '2026-12-04'}, [src()], [], generate=writer, agreement_verdict=verdict)
    assert 'Last Outlet reports Aurora 2 dead.' in writer.requests[0][0]
    checker = claim_checker()
    check_draft(draft, [src()], verdict, generate=checker)
    assert checker.requests[0][0].count('Last Outlet reports Aurora 2 dead.') == 2


def test_group_prioritizes_matched_old_event_among_600_index_events():
    import html
    import json
    import re
    from tr_events import group_events
    old = {'eventId': 'evt_old', 'slug': 'aurora-grounding', 'title': 'Aurora grounded at Zanzibar',
           'eventDate': '2026-11-20', 'publishedAt': '2026-11-20T10:00:00Z',
           'summary': 'Aurora struck a reef outside Zanzibar.'}
    index = [old] + [{'eventId': f'evt_{i}', 'title': f'Unrelated report {i}',
                      'eventDate': '2026-12-04', 'publishedAt': '2026-12-04T10:00:00Z'} for i in range(599)]
    def model(prompt, **kwargs):
        context = json.loads(html.unescape(re.search(r'<events>(\[.*?)</events>', prompt, re.S).group(1)))
        matches = [row for row in context if row['event_id'] == 'evt_old']
        assert matches and matches[0]['claims'] == 'Aurora struck a reef outside Zanzibar.'
        return {'events': [{'lead_ids': [1], 'event_id': 'evt_old', 'event_date': '2026-12-05',
                            'development_date': '2026-12-05', 'importance': 3, 'new_development': 'refloated'}]}
    result = group_events([lead()], index, generate=model, now=NOW)[0]
    assert result['event_id'] == 'evt_old' and result['event_date'] == '2026-11-20'
    assert result['follow_up_of'] == 'aurora-grounding'


@pytest.mark.parametrize('from_index', [True, False])
def test_exact_known_source_url_retains_event_when_model_omits_identity(from_index):
    from tr_events import group_events
    previous = {'event_id': 'evt_existing', 'eventId': 'evt_existing', 'event_date': '2026-12-04',
                'eventDate': '2026-12-04', 'slug': 'old-incident', 'published_slug': 'old-incident',
                'sources': [{'url': 'https://a.com/news'}], 'sourceUrls': [{'url': 'https://a.com/news'}]}
    model = generation({'events': [{'lead_ids': [1], 'event_date': '2026-12-05',
                                   'development_date': '2026-12-05', 'importance': 3}]})
    result = group_events([lead()], [previous] if from_index else [],
                          [] if from_index else [previous], generate=model, now=NOW)[0]
    assert result['event_id'] == 'evt_existing'
    assert result['event_date'] == '2026-12-04'
    assert result['follow_up_of'] == 'old-incident'


def test_known_url_cannot_be_moved_to_wrong_model_event_or_merge_two_events():
    from tr_events import group_events
    index = [{'eventId': 'evt_a', 'slug': 'one', 'eventDate': '2026-12-04', 'sourceUrls': ['https://a.com/news']},
             {'eventId': 'evt_b', 'slug': 'two', 'eventDate': '2026-12-04', 'sourceUrls': ['https://b.com/news']}]
    model = generation({'events': [{'lead_ids': [1], 'event_id': 'evt_b', 'follow_up_of': 'two',
                                   'event_date': '2026-12-05', 'development_date': '2026-12-05', 'importance': 3}]})
    event = group_events([lead()], index, generate=model, now=NOW)[0]
    assert event['event_id'] == 'evt_a' and event['follow_up_of'] == 'one'
    model = generation({'events': [{'lead_ids': [1, 2], 'event_date': '2026-12-05',
                                   'development_date': '2026-12-05', 'importance': 3}]})
    assert group_events([lead(), lead('https://b.com/news')], index, generate=model, now=NOW) == []


def test_pending_success_updates_event_before_deleting_job():
    from tr_events import queue_correction, resume_pending
    desk = Memory()
    desk.put('event', 'evt_a', {'event_id': 'evt_a', 'published_slug': 'original', 'needs_publish': True,
                               'pending_leads': [{'url': 'https://a.com/news'}], 'published_claims': '10 dead'})
    draft = {'slug': 'correction', 'status': 'developing', 'summary': 'A corrected the report to 2 dead.',
             'contentHtml': '<p>A earlier reported 10 dead.</p>', 'disputed': False}
    queue_correction(desk, {'event_id': 'evt_a'}, draft, 'original', NOW)
    results = resume_pending(desk, [], lambda payload: {'slug': 'correction', 'publishedAt': '2026-12-05T12:00:00Z'},
                             lambda *args: None, NOW)
    assert results[0]['ok'] is True
    event = desk.get('event', 'evt_a')
    assert event['published_slug'] == 'correction' and event['needs_publish'] is False
    assert event['pending_leads'] == [] and '2 dead' in event['published_claims']
    assert event['published_at'] == '2026-12-05T12:00:00Z'
    assert desk.get('slugmap', 'evt_a') == ['correction']
    assert desk.list('pending') == []


def test_group_includes_bounded_pdf_excerpt_under_generic_alert_title():
    import html
    import json
    import re
    from tr_events import group_events
    item = lead(summary='A tanker was attacked and seized near Hormuz. ' + 'Details. ' * 100)
    item.title = 'UKMTO warning'
    def model(prompt, **kwargs):
        rows = json.loads(html.unescape(re.search(r'<leads>(\[.*?)</leads>', prompt, re.S).group(1)))
        assert 'attacked and seized near Hormuz' in rows[0]['excerpt']
        assert len(rows[0]['title']) + len(rows[0]['excerpt']) <= 300
        return {'events': []}
    assert group_events([item], [], generate=model, now=NOW) == []


def test_recent_followup_reopens_source_recheck_after_old_event_creation():
    from tr_events import recheck_sources
    event={'event_id':'evt_old','created_at':'2026-11-01T00:00:00Z',
           'published_at':'2026-12-04T00:00:00Z','title':'Ship update',
           'sources':[{'url':'https://a.com/news','text':'old claim','published':'2026-11-01',
                       'checked_at':'2026-12-04T00:00:00Z'}]}
    now=datetime(2026,12,5,12,tzinfo=timezone.utc)
    updated,leads=recheck_sources(event,lambda u:src(u,text='corrected claim'),now)
    assert leads and updated['sources'][0]['text']=='corrected claim'


@pytest.mark.parametrize('left,right', [
    ('Reuters', 'REUTERS.'), ('According to Reuters', 'https://www.reuters.com/world/'),
    ('AP', 'The Associated Press'), ('A.P.', 'apnews.com'),
    ('AFP', 'Agence France-Presse'), ('AFP.', 'www.afp.com'),
    ('U.K.M.T.O.', 'United Kingdom Maritime Trade Operations'),
])
def test_agency_aliases_count_as_one_reporting_origin(left, right):
    from tr_events import agreement, publication_rule
    sources = [src(), src('https://b.com/news')]
    verdict = agreement({}, sources, generate=agreement_generation({'agrees': True, 'sources': [
        {'url': sources[0].url, 'outlet': 'A', 'origin': left},
        {'url': sources[1].url, 'outlet': 'B', 'origin': right}]}))
    assert verdict['independent'] == 1
    assert publication_rule({'importance': 3}, sources, verdict) == 'developing'


def test_different_agencies_remain_independent():
    from tr_events import agreement
    result = agreement({}, [src(), src('https://b.com/news')], generate=agreement_generation({'agrees': True, 'sources': [
        {'url': 'https://a.com/news', 'origin': 'Reuters', 'outlet': 'A'},
        {'url': 'https://b.com/news', 'origin': 'Associated Press', 'outlet': 'B'}]}))
    assert result['independent'] == 2


def test_group_rejections_only_cover_submitted_omitted_or_low_importance_versions():
    from tr_events import group_events
    leads = [lead(f'https://source{i}.com/news') for i in range(151)]
    rejected = []
    result = group_events(leads, [], generate=generation({'events': [
        {'lead_ids': [1], 'event_date': '2026-12-04', 'development_date': '2026-12-05', 'importance': 3},
        {'lead_ids': [2], 'event_date': 'bad-date', 'development_date': '2026-12-05', 'importance': 3},
        {'lead_ids': [3], 'event_date': '2026-12-04', 'development_date': '2026-12-05', 'importance': 2},
    ]}), now=NOW, rejected=rejected)
    rejected_urls = {row['lead'].url for row in rejected}
    assert leads[0].url not in rejected_urls  # Accepted event.
    assert leads[1].url not in rejected_urls  # Invalid response remains retryable.
    assert leads[2].url in rejected_urls and leads[3].url in rejected_urls
    assert leads[150].url not in rejected_urls  # Not submitted under the 150-lead bound.
    assert all(row['reason'] for row in rejected)
    assert len(result) == 2


def test_malformed_group_response_does_not_classify_any_lead_rejected():
    from tr_events import group_events
    rejected = []
    with pytest.raises(ValueError):
        group_events([lead()], [], generate=generation({'events': ['invalid']}), now=NOW, rejected=rejected)
    assert rejected == []


@pytest.mark.parametrize('left,right', [
    ('Bloomberg', 'https://www.bloomberg.com/news/articles/example'),
    ("Lloyd's List", 'lloydslist.com'), ('TradeWinds', 'tradewindsnews.com'),
    ('Foo_Bar', 'foo-bar'),
])
def test_publisher_name_and_domain_aliases_do_not_confirm_syndication(left, right):
    from tr_events import agreement
    verdict = agreement({}, [src(), src('https://b.com/news')], generate=agreement_generation({'agrees': True, 'sources': [
        {'url': 'https://a.com/news', 'outlet': 'A', 'origin': left},
        {'url': 'https://b.com/news', 'outlet': 'B', 'origin': right}]}))
    assert verdict['independent'] == 1


def test_pending_resume_retains_writer_corrected_incident_date():
    from tr_events import queue_correction, resume_pending
    desk = Memory()
    desk.put('event', 'evt_a', {'event_id': 'evt_a', 'event_date': '2026-12-03'})
    queue_correction(desk, {'event_id': 'evt_a'}, {'slug': 'new', 'eventDate': '2026-12-02'}, 'old', NOW)
    resume_pending(desk, [], lambda payload: {'slug': 'new', 'publishedAt': '2026-12-05T12:00:00Z'},
                   lambda *args: None, NOW)
    assert desk.get('event', 'evt_a')['event_date'] == '2026-12-02'


def test_group_with_only_invented_lead_id_cannot_mark_real_lead_rejected():
    from tr_events import group_events
    rejected = []
    with pytest.raises(ValueError):
        group_events([lead()], [], now=NOW, rejected=rejected, generate=generation({'events': [
            {'lead_ids': [999], 'event_date': '2026-12-04', 'development_date': '2026-12-05', 'importance': 3}]}))
    assert rejected == []


def test_index_publication_reconciles_stale_unpublished_desk_before_grouping():
    import copy
    import html
    import json
    import re
    from tr_events import group_events
    old = {'event_id': 'evt_a', 'title': 'Old grouping label', 'event_date': '2026-12-03',
           'published_claims': 'Outdated desk claim', 'needs_publish': True,
           'sources': [{'url': 'https://a.com/news', 'versions': [{'text': 'earlier evidence'}]}]}
    saved = copy.deepcopy(old)
    index = [{'eventId': 'evt_a', 'slug': 'earlier', 'eventDate': '2026-12-03',
              'publishedAt': '2026-12-04T10:00:00Z', 'summary': 'Earlier published claim'},
             {'eventId': 'evt_a', 'slug': 'published', 'eventDate': '2026-12-02',
              'publishedAt': '2026-12-05T10:00:00Z', 'summary': 'Actual published claim', 'status': 'confirmed'}]
    def model(prompt, **kwargs):
        context = json.loads(html.unescape(re.search(r'<events>(\[.*?)</events>', prompt, re.S).group(1)))
        candidate = next(row for row in context if row['event_id'] == 'evt_a')
        assert candidate['slug'] == 'published' and candidate['claims'] == 'Actual published claim'
        assert candidate['event_date'] == '2026-12-02'
        return {'events': [{'lead_ids': [1], 'event_id': 'evt_a', 'event_date': '2026-12-04',
                            'development_date': '2026-12-05', 'importance': 3}]}
    event = group_events([lead()], index, [old], generate=model, now=NOW)[0]
    assert event['follow_up_of'] == 'published' and event['published_slug'] == 'published'
    assert event['published_claims'] == 'Actual published claim' and event['event_date'] == '2026-12-02'
    assert event['sources'][0]['versions'][0]['text'] == 'earlier evidence'
    assert event['needs_publish'] is True
    assert old == saved


def test_accepted_seen_version_contains_checked_hash_and_latest_observed_date():
    from tr_events import persist_event
    desk = Memory()
    item = lead(source_hash='checked-hash', updated='2026-12-05T11:30:00Z')
    persist_event(desk, {'event_id': 'evt_one', 'lead_urls': [item.url]}, [item], NOW)
    seen = desk.get('seen', item.url)
    assert seen['source_hash'] == 'checked-hash' and seen['updated'] == '2026-12-05T11:30:00Z'


@pytest.mark.parametrize('previous_slug,expected', [
    ('older', 'Latest published title'), ('published', 'Rich retained evidence'),
])
def test_title_only_index_replaces_claims_only_when_publication_changed(previous_slug, expected):
    from tr_events import group_events
    old = {'event_id': 'evt_a', 'published_slug': previous_slug, 'event_date': '2026-12-04',
           'published_claims': 'Rich retained evidence'}
    index = [{'eventId': 'evt_a', 'slug': 'published', 'title': 'Latest published title',
              'eventDate': '2026-12-04', 'publishedAt': '2026-12-05T10:00:00Z'}]
    event = group_events([lead()], index, [old], now=NOW, generate=generation({'events': [
        {'lead_ids': [1], 'event_id': 'evt_a', 'event_date': '2026-12-04',
         'development_date': '2026-12-05', 'importance': 3}]}))[0]
    assert event['published_claims'] == expected
