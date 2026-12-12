"""Full desk runs against fake signed API responses, with real grouping, gates and recovery."""
import copy
import hashlib
import json

import trends_main
from tr_links import LinkResult
from tr_news import Lead
from test_tr_main import world, FakeSite, LEADS, DRAFT_A, EVENT_A, NOW, gen


def posts(site):
    return site.bodies('/api/trends/stories')


def live_posts(site):
    return [json.loads(kw['data']) for method, url, kw in site.calls
            if method == 'POST' and url.endswith('/api/trends/stories')]


def patches(site):
    return [(url.rsplit('/', 1)[-1], json.loads(kw['data'])) for method, url, kw in site.calls if method == 'PATCH']


def index_row(story):
    return {**story, 'publishedAt': '2026-12-04T12:21:00Z',
            'sourceUrls': [s['url'] for s in story['newsSources']]}


def test_single_blog_then_independent_confirmation_patches_without_duplicate_story(world):
    site = FakeSite()
    world['leads'] = [LEADS[0]]
    assert world['run'](site, gen([{**EVENT_A, 'lead_ids': [1]}]), argv=['--live']) == 0
    first = live_posts(site)[0]
    assert first['status'] == 'developing'
    site.index_rows = [index_row(first)]
    world['leads'] = [LEADS[1]]
    world['verdict'] = {'agrees': True, 'new_facts': False, 'sources': [
        {'url': LEADS[0].url, 'outlet': 'gCaptain', 'origin': 'gCaptain'},
        {'url': LEADS[1].url, 'outlet': 'Reuters', 'origin': 'Reuters'}]}
    event = {**EVENT_A, 'lead_ids': [1], 'follow_up_of': first['slug'], 'new_development': 'confirmation'}
    assert world['run'](site, gen([event]), argv=['--live']) == 0
    assert len(live_posts(site)) == 1
    assert patches(site)[0][1]['status'] == 'confirmed'
    assert len(patches(site)[0][1]['addSources']) == 2


def test_followup_more_than_seven_days_after_incident_passes_full_pipeline(world, monkeypatch):
    old_slug = 'talara-grounded'
    old_url, fresh_url = LEADS[0].url, LEADS[1].url
    old_text = 'Talara grounded on November 20. gCaptain reports the ship is stable.'
    fresh_text = 'Reuters reports Talara refloated on December 4.'
    row = {'slug': old_slug, 'eventId': 'evt_old', 'title': 'Talara grounded', 'summary': old_text,
           'eventDate': '2026-11-20', 'publishedAt': '2026-11-20T10:00:00Z',
           'sourceUrls': [old_url], 'status': 'confirmed', 'subjects': [{'kind': 'keyword', 'value': 'Talara'}]}
    site = FakeSite(index=[row], pages={old_slug: old_text})
    world['leads'] = [Lead(fresh_url, 'Talara refloated', 'Reuters', '2026-12-04', 'feed', '')]
    def check(session, url, source=True):
        return LinkResult(url, url, 200, True, '', old_text if url == old_url else fresh_text,
                          '2026-11-20' if url == old_url else '2026-12-04')
    monkeypatch.setattr(trends_main, 'check_url', check)
    draft = {**DRAFT_A, 'title': 'Talara refloated', 'summary': 'Reuters reports Talara refloated.',
             'paragraphs': [f'Reuters reports Talara refloated after the [grounding](https://www.marineradar.com/trends/{old_slug}).'],
             'subjects': [{'kind': 'keyword', 'value': 'Talara'}], 'social': {'x': '', 'instagram': '', 'forum': ''},
             'event_date': '2026-11-20'}
    event = {**EVENT_A, 'lead_ids': [1], 'event_date': '2026-11-20', 'development_date': '2026-12-04',
             'follow_up_of': old_slug, 'new_development': 'refloated'}
    assert world['run'](site, gen([event], drafts=(draft, draft)), argv=['--live']) == 0
    assert len(live_posts(site)) == 1
    assert live_posts(site)[0]['eventDate'] == '2026-11-20'
    assert live_posts(site)[0]['eventId'] == 'evt_old'
    assert live_posts(site)[0]['status'] == 'confirmed'


def test_source_change_survives_crash_before_grouping_and_publishes_correction(world, monkeypatch):
    slug, url = 'talara-incident', LEADS[0].url
    before, after = 'gCaptain reports Talara: 10 dead.', 'gCaptain corrects Talara: 2 dead.'
    row = {'slug': slug, 'eventId': 'evt_fix', 'title': 'Talara incident', 'eventDate': '2026-12-02',
           'publishedAt': '2026-12-02T10:00:00Z', 'status': 'developing', 'sourceUrls': [url]}
    site = FakeSite(index=[row], pages={slug: before})
    event = {'event_id': 'evt_fix', 'event_date': '2026-12-02', 'title': 'Talara incident', 'importance': 4,
             'published_slug': slug, 'published_claims': before, 'created_at': '2026-12-02T10:00:00Z',
             'lead_urls': [url], 'sources': [{'url': url, 'outlet': 'gCaptain', 'text': before,
               'hash': hashlib.sha256(before.encode()).hexdigest(), 'published': '2026-12-02',
               'checked_at': '2026-12-03T10:00:00Z'}]}
    site.desk['event', 'evt_fix'] = {'value': event, 'expiresAt': '2026-12-09T10:00:00Z'}
    world['leads'] = []
    monkeypatch.setattr(trends_main, 'check_url', lambda session, url, source=True:
                        LinkResult(url, url, 200, True, '', after, '2026-12-02', site_name='gCaptain'))
    def interrupted(prompt):
        raise RuntimeError('process interrupted before grouping')
    assert world['run'](site, interrupted, argv=['--live']) == 1
    assert site.desk['event', 'evt_fix']['value']['pending_leads']
    world['verdict'] = {'agrees': False, 'new_facts': True, 'same_source_correction': True,
                         'sources': [{'url': url, 'outlet': 'gCaptain', 'origin': 'gCaptain'}]}
    draft = {**DRAFT_A, 'title': 'Talara casualty correction', 'summary': 'gCaptain corrects its Talara report.',
             'paragraphs': [f'gCaptain earlier reported 10 dead on Talara in the [earlier report](https://www.marineradar.com/trends/{slug}), then corrected its report to 2 dead.'],
             'subjects': [{'kind': 'keyword', 'value': 'Talara'}], 'social': {'x': '', 'instagram': '', 'forum': ''},
             'event_date': '2026-12-02'}
    group = {**EVENT_A, 'lead_ids': [1], 'event_date': '2026-12-02', 'development_date': '2026-12-04',
             'follow_up_of': slug, 'new_development': 'correction'}
    assert world['run'](site, gen([group], drafts=(draft, draft)), argv=['--live']) == 0
    assert len(live_posts(site)) == 1
    assert live_posts(site)[0]['disputed'] is False  # One-source corrections meet the binding POST contract.
    # Only after the gated follow-up is published, and in one PATCH naming it.
    assert patches(site) == [(slug, {'disputed': True, 'correctedBy': live_posts(site)[0]['slug']})]
    assert site.desk['event', 'evt_fix']['value']['pending_leads'] == []


def test_conflicting_first_reports_publish_developing_with_both_attributions(world):
    site = FakeSite()
    world['leads'] = LEADS[:2]
    world['verdict'] = {'agrees': False, 'new_facts': True, 'sources': [
        {'url': LEADS[0].url, 'outlet': 'gCaptain', 'origin': 'gCaptain'},
        {'url': LEADS[1].url, 'outlet': 'Reuters', 'origin': 'Reuters'}]}
    draft = {**DRAFT_A, 'title': 'Reports differ on Talara',
             'paragraphs': ['gCaptain reports Talara was seized. Reuters reports Talara remains underway.']}
    assert world['run'](site, gen([EVENT_A], drafts=(draft, draft)), argv=['--live']) == 0
    story = live_posts(site)[0]
    assert story['status'] == 'developing' and story['disputed'] is True
    assert 'gCaptain' in story['contentHtml'] and 'Reuters' in story['contentHtml']


def test_unsupported_casualty_claim_is_rewritten_once_then_skipped(world):
    site, prompts = FakeSite(), []
    world['leads'] = LEADS[:2]
    world['draft_checks'] = [{'supported': False, 'unsupported': ['10 dead unsupported; 2 dead and 10 missing']},
                             {'supported': False, 'unsupported': ['10 dead unsupported']}]
    assert world['run'](site, gen([EVENT_A], seen=prompts), argv=['--live']) == 0
    assert not live_posts(site)
    assert len([p for p in prompts if p.startswith('You write')]) == 2
    assert 'unsupported claims after rewrite' in world['sent'][0][2]


def test_dry_run_cannot_change_live_event_or_confirm_live_story(world):
    site = FakeSite()
    world['leads'] = [LEADS[0]]
    assert world['run'](site, gen([{**EVENT_A, 'lead_ids': [1]}]), argv=['--live']) == 0
    first = live_posts(site)[0]
    site.index_rows = [index_row(first)]
    site.pages[first['slug']] = 'gCaptain reports Talara was seized.'
    live_before = copy.deepcopy(site.desk)
    world['leads'] = LEADS[:2]
    event = {**EVENT_A, 'follow_up_of': first['slug']}
    assert world['run'](site, gen([event])) == 0
    assert len(live_posts(site)) == 1 and patches(site) == []
    assert {key: row for key, row in site.desk.items() if not key[0].startswith('dry:')} == live_before
    assert any(ns.startswith('dry:') for ns, key in site.desk)


def test_resumed_pending_publish_clears_event_replay_for_current_and_next_run(world):
    site = FakeSite()
    world['leads'] = [LEADS[0]]
    assert world['run'](site, gen([{**EVENT_A, 'lead_ids': [1]}]), argv=['--live']) == 0
    original = live_posts(site)[0]
    site.index_rows = [index_row(original)]
    eid = original['eventId']
    event = site.desk['event', eid]['value']
    event['needs_publish'] = True
    event['pending_leads'] = [dict(vars(LEADS[0]), event_id=eid)]
    corrected = {**original, 'slug': 'talara-correction', 'title': 'Talara correction',
                 'summary': 'gCaptain corrected the Talara report.', 'contentHtml': '<p>gCaptain corrected the Talara report.</p>'}
    site.desk['pending', eid + ':' + original['slug']] = {'expiresAt': None, 'value': {
        'event_id': eid, 'draft': corrected, 'original_slug': original['slug'],
        'created_at': '2026-12-04T12:00:00Z', 'failures': 0}}
    world['leads'] = []
    def no_replay(prompt):
        raise AssertionError('resumed correction must not reach grouping again')
    assert world['run'](site, no_replay, argv=['--live']) == 0
    assert len(live_posts(site)) == 2
    state = site.desk['event', eid]['value']
    assert state['published_slug'] == 'talara-correction'
    assert state['pending_leads'] == [] and state['needs_publish'] is False
    assert 'corrected the Talara report' in state['published_claims']
    site.index_rows.append(index_row(corrected))
    assert world['run'](site, no_replay, argv=['--live']) == 0
    assert len(live_posts(site)) == 2


def test_failed_pending_correction_excludes_normal_regeneration_until_job_recovers(world):
    from tr_testkit import Resp
    site = FakeSite()
    world['leads'] = [LEADS[0]]
    assert world['run'](site, gen([{**EVENT_A, 'lead_ids': [1]}]), argv=['--live']) == 0
    original = live_posts(site)[0]
    site.index_rows = [index_row(original)]
    site.pages[original['slug']] = original['contentHtml']
    eid = original['eventId']
    event = site.desk['event', eid]['value']
    event['needs_publish'] = True
    event['pending_leads'] = [dict(vars(LEADS[0]), event_id=eid)]
    corrected = {**original, 'slug': 'queued-correction', 'title': 'Stored correction',
                 'summary': 'gCaptain corrected the Talara report.', 'contentHtml': '<p>Stored correction.</p>'}
    key = ('pending', eid + ':' + original['slug'])
    site.desk[key] = {'expiresAt': None, 'value': {
        'event_id': eid, 'draft': corrected, 'original_slug': original['slug'],
        'created_at': '2026-12-04T12:00:00Z', 'failures': 0}}
    # Recovery fails preflight once; a regenerated draft must not bypass this job.
    site.dry = [Resp(422), Resp(200)]
    prompts = []
    group = {**EVENT_A, 'lead_ids': [1], 'event_id': eid, 'follow_up_of': original['slug']}
    assert world['run'](site, gen([group], seen=prompts), argv=['--live']) == 0
    assert len(live_posts(site)) == 1
    assert all(prompt.startswith('You choose') for prompt in prompts)
    assert site.desk[key]['value']['draft'] == corrected
    assert site.desk[key]['value']['failures'] == 1
    # Next run resumes the original payload exactly once and links that slug.
    world['leads'] = []
    assert world['run'](site, gen([]), argv=['--live']) == 0
    assert [story['slug'] for story in live_posts(site)] == [original['slug'], 'queued-correction']
    assert key not in site.desk
    assert patches(site)[-1] == (original['slug'], {'disputed': True, 'correctedBy': 'queued-correction'})
    assert all('correctedBy' in body for _, body in patches(site) if body.get('disputed'))


def _published_developing(world, site):
    world['leads'] = [LEADS[0]]
    assert world['run'](site, gen([{**EVENT_A, 'lead_ids': [1]}]), argv=['--live']) == 0
    first = live_posts(site)[0]
    assert first['status'] == 'developing'
    site.index_rows = [index_row(first)]
    site.pages[first['slug']] = 'gCaptain reports Iranian forces seized the tanker Talara on Wednesday.'
    return first


def test_disagreement_that_publishes_nothing_patches_nothing(world):
    site = FakeSite()
    first = _published_developing(world, site)
    world['leads'] = [LEADS[1]]
    world['verdict'] = {'agrees': False, 'new_facts': True, 'sources': [
        {'url': LEADS[0].url, 'outlet': 'gCaptain', 'origin': 'gCaptain'},
        {'url': LEADS[1].url, 'outlet': 'Reuters', 'origin': 'Reuters'}]}
    # The correcting follow-up fails a gate (an unsupported number), so it is never published.
    bad = {**DRAFT_A, 'paragraphs': ['gCaptain reports 99 crew were detained.']}
    event = {**EVENT_A, 'lead_ids': [1], 'follow_up_of': first['slug'], 'new_development': 'conflict'}
    assert world['run'](site, gen([event], drafts=(bad, bad)), argv=['--live']) == 0
    assert len(live_posts(site)) == 1
    assert patches(site) == []
    assert not [key for key in site.desk if key[0] == 'pending']


def test_single_source_disagreement_rejected_by_publication_rule_patches_nothing(world, monkeypatch):
    site = FakeSite()
    first = _published_developing(world, site)
    world['leads'] = [LEADS[1]]
    world['verdict'] = {'agrees': False, 'new_facts': True, 'same_source_correction': False, 'sources': [
        {'url': LEADS[1].url, 'outlet': 'Reuters', 'origin': 'Reuters'}]}
    def only_new(session, url, source=True):
        # The earlier source is gone, so one disagreeing source remains and publication_rule returns None.
        return LinkResult(url, url, 200, url == LEADS[1].url, '', 'Reuters reports Talara is underway.', '2026-12-03')
    monkeypatch.setattr(trends_main, 'check_url', only_new)
    event = {**EVENT_A, 'lead_ids': [1], 'follow_up_of': first['slug'], 'new_development': 'conflict'}
    prompts = []
    assert world['run'](site, gen([event], seen=prompts), argv=['--live']) == 0
    assert not [p for p in prompts if p.startswith('You write')]
    assert patches(site) == [] and len(live_posts(site)) == 1


def test_published_correction_whose_patch_failed_is_linked_by_a_later_run(world):
    from tr_testkit import Resp

    class PatchFails(FakeSite):
        fail = True
        def request(self, method, url, **kw):
            if method == 'PATCH' and self.fail:
                self.calls.append((method, url, kw))
                return Resp(503)
            return super().request(method, url, **kw)
    site = PatchFails()
    first = _published_developing(world, site)
    world['leads'] = [LEADS[1]]
    world['verdict'] = {'agrees': False, 'new_facts': True, 'sources': [
        {'url': LEADS[0].url, 'outlet': 'gCaptain', 'origin': 'gCaptain'},
        {'url': LEADS[1].url, 'outlet': 'Reuters', 'origin': 'Reuters'}]}
    draft = {**DRAFT_A, 'title': 'Reports differ on Talara',
             'paragraphs': [f'gCaptain reports Talara was seized, as in the [earlier report](https://www.marineradar.com/trends/{first["slug"]}). '
                            'Reuters reports Talara remains underway.']}
    event = {**EVENT_A, 'lead_ids': [1], 'follow_up_of': first['slug'], 'new_development': 'conflict'}
    assert world['run'](site, gen([event], drafts=(draft, draft)), argv=['--live']) == 0
    follow_up = live_posts(site)[1]
    [job] = [row['value'] for (ns, _), row in site.desk.items() if ns == 'pending']
    assert job['published_slug'] == follow_up['slug'] and job['failures'] == 1
    site.fail = False
    site.index_rows.append(index_row(follow_up))
    world['leads'] = []
    assert world['run'](site, gen([]), argv=['--live']) == 0
    assert len(live_posts(site)) == 2, 'the follow-up is not published twice'
    assert patches(site)[-1] == (first['slug'], {'disputed': True, 'correctedBy': follow_up['slug']})
    assert all(body == {'disputed': True, 'correctedBy': follow_up['slug']} for _, body in patches(site))
    assert not [key for key in site.desk if key[0] == 'pending']


def test_confirmation_upgrade_is_blocked_when_the_new_source_fails_the_source_gate(world, monkeypatch):
    site = FakeSite()
    first = _published_developing(world, site)
    world['leads'] = [LEADS[1]]
    world['verdict'] = {'agrees': True, 'new_facts': False, 'sources': [
        {'url': LEADS[0].url, 'outlet': 'gCaptain', 'origin': 'gCaptain'},
        {'url': LEADS[1].url, 'outlet': 'Reuters', 'origin': 'Reuters'}]}
    original = trends_main.check_url
    def stale_second(session, url, source=True):
        result = original(session, url, source=source)
        if url == LEADS[1].url:
            result.published = '2026-11-20'  # more than seven days from the development
        return result
    monkeypatch.setattr(trends_main, 'check_url', stale_second)
    event = {**EVENT_A, 'lead_ids': [1], 'follow_up_of': first['slug'], 'new_development': 'confirmation'}
    assert world['run'](site, gen([event]), argv=['--live']) == 0
    assert patches(site) == [], 'no status change or addSources before the source gate passes'
    assert 'confirmation not applied: sources:' in world['sent'][-1][2]
