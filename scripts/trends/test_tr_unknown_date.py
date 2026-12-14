"""An unknown incident day is not the date a report was published."""
import trends_main
from test_tr_events_gates import draft, gate, source
from test_tr_main import DRAFT_A, EVENT_A, FakeSite, NOW, gen, world
from tr_report import Report
from tr_testkit import Resp


def test_unknown_incident_needs_a_supported_current_development():
    assert gate(event_date=None, development_date='2026-12-05') == []
    for day in (None, '', '2026-12-32', '2026-12-06', '2026-12-04'):
        assert gate(event_date=None, development_date=day)
    assert gate(event_date=None, development_date='2026-12-01', sources=[source(published='2026-12-01')])
    assert gate(event_date=None, development_date='2026-12-05', sources=[source(published=None)])
    assert gate(event_date=None, development_date='2026-12-05', status='confirmed')
    assert gate(event_date='', development_date='2026-12-05')
    assert gate(event_date='2026-12-04', development_date='2026-12-05')


def test_followup_cannot_erase_a_known_incident_or_use_history_as_current_evidence():
    args = dict(event_date=None, development_date='2026-12-05', new_development='refloated',
                index=[{'slug': 'old', 'eventId': 'evt_one', 'eventDate': '2026-11-25'}])
    followup = draft(follow_up_of='old')
    assert gate(followup, **args)
    args['index'][0]['eventDate'] = None
    assert gate(followup, **args) == []
    assert gate(followup, **args, sources=[source(published=None)],
                earlier_sources=[{'url': 'https://a.com/old', 'published': '2026-12-05'}])


def test_dated_retains_known_incident_but_allows_unknown_to_be_resolved(tmp_path):
    run = trends_main.Run(None, None, None, NOW, True, tmp_path, Report(dry=True))
    event = dict(follow_up_of='old', event_date=None, development_date='2026-12-03')
    for day in (None, '2026-11-25'):
        updated, inputs = run.dated(event, {}, dict(DRAFT_A, event_date=day))
        assert updated['event_date'] == inputs['event_date'] == day
        assert inputs['development_date'] == '2026-12-03'
    known = dict(event, event_date='2026-11-25')
    for day in (None, '2026-12-03'):
        assert run.dated(known, {}, dict(DRAFT_A, event_date=day)) == (None, None)
    for day in (None, '2026-12-05', '2026-11-30', 'invalid'):
        assert run.dated(dict(event, development_date=day), {}, dict(DRAFT_A, event_date=None)) == (None, None)


def test_unknown_incident_survives_slug_retry_publication_and_desk(world):
    site = FakeSite(dry=[Resp(409, {'reason': 'duplicate-slug'}), Resp(200)])
    event = dict(EVENT_A, event_date=None, development_date='2026-12-03')
    story = dict(DRAFT_A, event_date=None)
    assert world['run'](site, gen([event], drafts=(story,)), argv=['--live']) == 0
    first, retry, live = site.bodies('/api/trends/stories')
    assert first['eventDate'] is retry['eventDate'] is live['eventDate'] is None
    assert live['slug'].endswith('-2026-12-03')
    assert site.desk['event', live['eventId']]['value']['event_date'] is None
    assert world['cards'][0][2] == 'Maritime news'


def test_recovery_uses_neutral_card_and_preserves_null_in_index(world, tmp_path):
    site = FakeSite()
    client = trends_main.SiteClient(site, 'https://www.marineradar.com', 'test')
    run = trends_main.Run(client, site, None, NOW, False, tmp_path, Report(dry=False))
    story = trends_main.assemble_story(DRAFT_A, {'event_id': 'evt_one', 'event_date': None},
        [{'url': 'https://a.com/news', 'title': 'Tanker', 'outlet': 'A'}], 'cover', NOW)
    run.publish_pending(story)
    assert world['cards'][0][2] == 'Maritime news'
    assert run.index[0]['eventDate'] is None
