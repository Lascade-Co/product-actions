from datetime import datetime, timezone

from tr_gates import check_story
from tr_links import LinkResult

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def source(url='https://a.com/news', text='Aurora refloated today.', published='2026-12-05'):
    return LinkResult(url, url, 200, True, '', text, published)


def draft(**kw):
    result = {'title': 'Aurora refloated', 'summary': 'A reports Aurora refloated.',
            'paragraphs': ['A reports Aurora refloated.'], 'subjects': [{'kind': 'keyword', 'value': 'Aurora'}],
            'social': {}, 'follow_up_of': None, **kw}
    if result.get('follow_up_of'):
        result['paragraphs'] = result['paragraphs'] + [
            f"See [the earlier report](https://www.marineradar.com/trends/{result['follow_up_of']})."]
    return result


def gate(d=None, sources=None, **kw):
    args = {'sources': sources or [source()], 'index': [], 'related_texts': {}, 'event_date': '2026-12-05',
            'now': NOW, 'status': 'developing', 'event_id': 'evt_one',
            'agreement_verdict': {'agrees': True, 'independent': 1,
                                  'sources': [{'url': 'https://a.com/news', 'outlet': 'A', 'origin': 'a.com'}]}}
    args.update(kw)
    return check_story(d or draft(), **args)[0]


def test_developing_named_source_and_official_confirmation():
    assert gate() == []
    assert gate(status='confirmed')
    assert gate(status='confirmed', official_urls=['https://a.com/news']) == []
    assert gate(status='developing', agreement_verdict={})


def test_independence_and_reports_differ_attributions():
    sources = [source(), source('https://b.com/news')]
    verdict = {'agrees': True, 'independent': 1}
    assert any('independent' in x for x in gate(sources=sources, status='confirmed', agreement_verdict=verdict))
    verdict = {'agrees': False, 'independent': 2, 'required_attributions': ['A', 'B'],
               'sources': [{'url': 'https://a.com/news', 'outlet': 'A'}, {'url': 'https://b.com/news', 'outlet': 'B'}]}
    assert any('attribution' in x for x in gate(sources=sources, agreement_verdict=verdict))
    assert gate(draft(paragraphs=['A reports Aurora refloated. B reports Aurora remains aground.']),
                sources=sources, agreement_verdict=verdict) == []
    assert gate(agreement_verdict=verdict)


def test_event_identity_allows_two_hormuz_incidents_but_blocks_same_event_repeat():
    previous = [{'slug': 'old', 'eventId': 'evt_old', 'eventDate': '2026-12-04',
                 'subjects': ['Aurora'], 'sourceUrls': ['https://a.com/old']}]
    assert gate(index=previous) == []
    assert any(x.startswith('repeat:') for x in gate(index=previous, event_id='evt_old'))
    assert gate(draft(follow_up_of='old'), index=previous, event_id='evt_old', new_development='refloated') == []


def test_source_reuse_allowed_across_entire_event_chain_only():
    index = [{'slug': 'one', 'eventId': 'evt_one', 'sourceUrls': ['https://a.com/news']},
             {'slug': 'two', 'eventId': 'evt_one', 'sourceUrls': ['https://a.com/news']}]
    assert gate(draft(follow_up_of='two'), index=index, new_development='confirmation') == []
    assert gate(draft(follow_up_of='two'), index=index, event_id='evt_other', new_development='confirmation')


def test_followup_uses_retained_incident_evidence_and_fresh_development():
    earlier = [{'url': 'https://a.com/old', 'text': 'Aurora grounded on November 25.', 'published': '2026-11-25'}]
    assert gate(draft(follow_up_of='old'), event_date='2026-11-25', development_date='2026-12-05',
                earlier_sources=earlier, new_development='refloated', index=[{'slug': 'old'}]) == []
    assert gate(event_date='2026-11-25', development_date='2026-12-05')
    assert gate(event_date='2026-12-05', development_date='2026-12-06')


def test_correction_unchanged_page_date_uses_observed_change_date():
    fresh = source(text='Aurora: 2 dead.', published='2026-11-27')
    fresh.development_date = '2026-12-05'
    earlier = [{'url': fresh.url, 'outlet': 'A', 'text': 'Aurora: 10 dead.', 'published': '2026-11-27'}]
    verdict = {'agrees': False, 'same_source_correction': True, 'independent': 1,
               'required_attributions': ['A'], 'sources': [{'url': fresh.url, 'outlet': 'A'}]}
    corrected = draft(title='Aurora casualty correction', summary='A corrects Aurora casualty report.',
                      paragraphs=['A earlier reported 10 dead on Aurora, then corrected its report to 2 dead.'],
                      follow_up_of='old')
    assert gate(corrected, sources=[fresh], event_date='2026-11-27', development_date='2026-12-05',
                earlier_sources=earlier, new_development='correction', agreement_verdict=verdict,
                index=[{'slug': 'old'}]) == []
    unsupported = draft(paragraphs=['Aurora had 10 dead. A corrects its report to 2 dead.'])
    assert any(x.startswith('facts:') for x in gate(unsupported, sources=[fresh], event_date='2026-11-27',
               development_date='2026-12-05', earlier_sources=earlier, agreement_verdict=verdict))


def test_followup_can_reuse_old_source_alongside_a_fresh_development():
    old = source(text='Aurora grounded on November 25.', published='2026-11-25')
    fresh = source('https://b.com/refloated', text='Aurora refloated today.', published='2026-12-05')
    earlier = [{'url': old.url, 'text': old.text, 'published': old.published}]
    verdict = {'agrees': True, 'independent': 2, 'sources': [{'url': old.url, 'outlet': 'A'},
                                                         {'url': fresh.url, 'outlet': 'B'}]}
    assert gate(draft(follow_up_of='old'), sources=[old, fresh], event_date='2026-11-25',
                development_date='2026-12-05', earlier_sources=earlier, status='confirmed',
                agreement_verdict=verdict, lead_dates=['2026-11-25', '2026-12-05'],
                new_development='refloated', index=[{'slug': 'old'}]) == []
    assert gate(draft(follow_up_of='old'), sources=[old], event_date='2026-11-25',
                development_date='2026-12-05', earlier_sources=earlier, new_development='refloated')
