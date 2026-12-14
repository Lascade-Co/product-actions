from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tr_events import group_events


NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)
OLD = {'eventId': 'evt_old', 'slug': 'tanker-in-hormuz', 'eventDate': '2026-11-22',
       'title': 'Oil Tanker Hits Mine in Strait of Hormuz', 'sourceUrls': ['https://old.test/report'],
       'subjects': [{'kind': 'place', 'value': 'Hormuz'}]}
NEW = SimpleNamespace(url='https://new.test/report', title='Oil Tanker Hits Mine in Strait of Hormuz',
                      date='2026-12-13', summary='UKMTO reports damage to an unnamed tanker.')


def grouped(lead=NEW, previous=OLD, desk=(), **changes):
    group = dict(lead_ids=[1], event_date=previous['eventDate'], development_date=lead.date,
                 importance=4, title='Old tanker incident updated', new_development='Old incident confirmed')
    group.update(changes)
    return group_events([lead], [previous], desk, now=NOW, generate=lambda *a, **kw: {'events': [group]})[0]


@pytest.mark.parametrize('link', [{'event_id': 'evt_old'}, {'follow_up_of': OLD['slug']},
                                 {'event_id': 'evt_old', 'follow_up_of': OLD['slug']}])
@pytest.mark.parametrize('day', ['2026-11-22', '2026-12-02'])
def test_even_identical_unnamed_tanker_headlines_do_not_establish_an_old_incident(link, day):
    desk = [{'event_id': 'evt_old', 'sources': [{'url': OLD['sourceUrls'][0]}], 'needs_publish': True}]
    event = grouped(previous=dict(OLD, eventDate=day), desk=desk, **link)
    assert event['event_id'] != 'evt_old'
    assert event['event_date'] is None and event['development_date'] == NEW.date
    assert event['lead_urls'] == event['new_lead_urls'] == [NEW.url]
    assert not event.get('sources') and not event['prior_source_urls'] and not event['published_claims']
    assert not event['follow_up_of'] and not event.get('earlier_event_date')
    assert event['title'] == NEW.title and not event['new_development']


def test_backdating_both_model_dates_cannot_bypass_new_lead_date():
    event = grouped(event_id='evt_old', development_date=OLD['eventDate'])
    assert event['event_date'] is None and event['development_date'] == NEW.date
    assert event['lead_urls'] == [NEW.url]


def test_sparse_index_does_not_absorb_unnamed_incident():
    old = {k: v for k, v in OLD.items() if k not in ('title', 'subjects')}
    assert grouped(previous=old, event_id='evt_old')['event_id'] != 'evt_old'


def test_new_vessel_name_is_not_a_match_to_an_unidentified_old_incident():
    old = {k: v for k, v in OLD.items() if k not in ('title', 'subjects')}
    lead = SimpleNamespace(**{**vars(NEW), 'title': 'Aurora grounded'})
    assert grouped(lead, old, event_id='evt_old')['event_id'] != 'evt_old'


def test_plural_vessel_type_is_not_a_ship_name():
    old = dict(OLD, title='Tankers struck mines off Hormuz')
    lead = SimpleNamespace(**{**vars(NEW), 'title': 'Tankers struck more mines off Hormuz'})
    assert grouped(lead, old, event_id='evt_old')['event_id'] != 'evt_old'


def test_different_official_incident_numbers_override_same_day_location_match():
    old = dict(OLD, eventDate=NEW.date, title='UKMTO 123/2026: tanker damaged')
    lead = SimpleNamespace(**{**vars(NEW), 'title': 'UKMTO 124/2026: tanker damaged'})
    assert grouped(lead, old, event_id='evt_old')['event_id'] != 'evt_old'


def test_rejected_link_keeps_distinct_new_incident_date():
    event = grouped(event_id='evt_old', event_date='2026-12-12')
    assert event['event_date'] == '2026-12-12' and event['lead_urls'] == [NEW.url]


def test_named_vessel_in_excerpt_and_salvage_update_retain_original_evidence():
    old = dict(OLD, subjects=[{'kind': 'keyword', 'value': 'Blue Pearl'}])
    lead = SimpleNamespace(**{**vars(NEW), 'title': 'Tanker refloated', 'summary': 'Salvors refloated BLUE PEARL.'})
    event = grouped(lead, old, event_id='evt_old', event_date=lead.date)
    assert event['event_id'] == 'evt_old' and event['event_date'] == OLD['eventDate']
    assert event['lead_urls'] == [NEW.url, *OLD['sourceUrls']]


def test_same_named_ship_and_place_do_not_link_a_different_casualty():
    old = dict(OLD, title='Blue Pearl grounded in Hormuz', subjects=[{'kind': 'keyword', 'value': 'Blue Pearl'}])
    lead = SimpleNamespace(**{**vars(NEW), 'title': 'Blue Pearl collides with bulker in Hormuz'})
    assert grouped(lead, old, event_id='evt_old')['event_id'] != 'evt_old'


def test_explicit_original_date_and_casualty_identify_unnamed_incident():
    lead = SimpleNamespace(**{**vars(NEW), 'summary': 'Inquiry into the November 22 mine incident.'})
    assert grouped(lead, event_id='evt_old')['event_id'] == 'evt_old'


def test_official_incident_reference_in_new_evidence_identifies_update():
    old = dict(OLD, title='UKMTO 123/2026: tanker damaged')
    lead = SimpleNamespace(**{**vars(NEW), 'title': 'Update: UKMTO 123/2026'})
    assert grouped(lead, old, event_id='evt_old')['event_id'] == 'evt_old'


def test_trusted_recheck_identity_survives_uninformative_headline():
    lead = SimpleNamespace(**vars(NEW), event_id='evt_old', provider='recheck')
    event = grouped(lead, event_date=lead.date)
    assert event['event_id'] == 'evt_old' and event['event_date'] == OLD['eventDate']
