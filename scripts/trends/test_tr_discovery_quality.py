"""Replay off-topic search results without sending paid requests."""
from datetime import timedelta

import pytest

from test_tr_news import KEYS, NOW, SearchDesk, gemini, routes, sc
from tr_news import find_news, targeted_search, worth_searching
from tr_testkit import Fake, Resp
from tr_social import discover


def test_only_current_maritime_results_enter_grouping_not_the_search_phrase():
    titles = ['One of the last surviving Navajo Code Talkers from WWII has died',
              'Thomas Begay, one of the last Navajo Code Talkers, leaves a legacy',
              'December 2026 | Veterans Affairs Canada', 'List of friendly fire incidents - Wikipedia',
              'Wrecked at Oswego was the fate of many — How the Albacore went down',
              'Shipping rates hit new highs as carrier profits rise', 'Tanker ablaze near Fujairah']
    results = [{'title': title, 'url': f'https://example.org/report/{i}'} for i, title in enumerate(titles)]
    results.append({'title': 'Eight rescued', 'description': 'A fishing boat sank off Bangladesh',
                    'url': 'https://example.org/incident/8'})
    raw = Fake(routes(g=gemini(text='NONE'), s=sc(results)))
    leads, failures = find_news(raw, ['cargo ship fire'], NOW, KEYS)
    assert not failures
    assert [lead.title for lead in leads] == ['Tanker ablaze near Fujairah', 'Eight rescued']
    assert raw.calls[-1][2]['params']['date_posted'] == 'last-day'


def test_unrelated_queued_tip_cannot_consume_only_paid_slot():
    raw, desk = Fake(routes()), SearchDesk()
    desk.put('search_queue', 'old', {'query':'World War II ship sinking anniversary', 'active':True,
                                    'queued_at':'2026-12-04T09:00:00Z','order':0})
    targeted_search(raw, ['Port Vale striker hits winner', 'Cargo ship aground off Malta'], NOW, KEYS, desk)
    assert [c[2]['params']['query'] for c in raw.calls] == ['Cargo ship aground off Malta news']
    assert not desk.list('search_queue')


def test_repeat_tip_does_not_extend_the_queue_forever():
    raw, desk = Fake(routes()), SearchDesk()
    raw.refused = {'scrapecreators': 402}
    for offset in (0, 5):
        desk.now = NOW + timedelta(hours=offset)
        targeted_search(raw, ['Ship fire near Dover'], desk.now, KEYS, desk)
    desk.now = NOW + timedelta(hours=6)
    assert not desk.list('search_queue')


def test_social_sweep_drops_stale_known_dates_and_preserves_current_incident():
    raw = Fake({'/reddit/':Resp(payload={'posts':[
        {'title':'Tanker fire near Dover','created_at':(NOW-timedelta(days=4)).isoformat()},
        {'title':'Port strike delays ships', 'created_at':NOW.isoformat()},
        {'title':'My cruise ship vacation', 'created_at':NOW.isoformat()}]}),
        '/instagram/':Resp(payload={'reels':[]}), '/tiktok/':Resp(payload={'data':[]}),
        '/youtube/':Resp(payload={'videos':[]})})
    assert discover(raw, ['ship incident'], NOW, 'fixture') == (['Port strike delays ships'], [])


def test_grounding_line_is_a_better_title_than_a_domain():
    raw = Fake(routes(g=gemini()))
    leads, _ = find_news(raw, ['ship seizure'], NOW, {'gemini':'fixture'})
    assert 'Tanker seized off Oman' in leads[0].title and leads[0].outlet == 'reuters.com'


def test_reference_page_is_not_a_news_source_even_after_redirect():
    wrapper = 'https://vertexaisearch.cloud.google.com/grounding-api-redirect/a'
    raw = Fake({wrapper: Resp(302, headers={'location':'https://en.wikipedia.org/wiki/Tanker_fire'}),
                'generativelanguage':gemini(chunks=[{'web':{'uri':wrapper,'title':'Tanker fire'}}])})
    leads, _ = find_news(raw, ['ship fire'], NOW, {'gemini':'fixture'})
    assert not leads and any(call[1] == wrapper for call in raw.calls)


@pytest.mark.parametrize('headline', [
    'Port Vale hit late winner in derby', 'Air carrier cancels flights after strike',
    'Crew member killed during filming', 'Ship fire anniversary remembered by veterans',
    'Container shipping rates hit record highs', 'Tanker stock prices hit 52-week high',
    'Naval history: ship sunk in World War II', 'How a 1929 ship collision changed the world',
    'Port of Seattle airport cancels flights after storm',
    'Iconic cruise company to shut down after 41 years - Yahoo Finance',
    'Houthis claim strikes on Saudi energy facilities',
    'Lambton County collision claims life of Port Lambton senior: OPP',
    'Port Lambton driver, 77, killed in 2-vehicle crash: OPP',
    'Ports in a storm: on Sagarmala 2.0',
])
def test_ambiguous_paid_tips(headline):
    assert not worth_searching(headline)


@pytest.mark.parametrize('headline', [
    'Port shutdown', 'Collision at sea', 'MV Aurora runs aground', 'Ship rescued after engine failure',
    'Coast Guard rescues crew from sinking fishing vessel', 'Port of Rotterdam reopens after strike',
    'Oil tanker hit by projectile in Strait of Hormuz', 'Ship fire closes port near WWII memorial',
    'Freight rates rise after attacks force ships to divert around Africa',
    'Port of Rotterdam closed after collision', 'Houthi strike disrupts Red Sea shipping',
    'Cruise company reports fire on ship', 'Port closed following truck collision at terminal',
])
def test_real_disruptions_remain_eligible(headline):
    assert worth_searching(headline)
