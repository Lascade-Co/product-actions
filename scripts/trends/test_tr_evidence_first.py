"""Evidence selection, uncertain dates, and typography at the editorial boundaries."""
import json

import pytest

from test_tr_claim_verification import block
from test_tr_events import NOW, generation, lead, src
from test_tr_main import DRAFT_A, EVENT_A, FakeSite, gen, world
from tr_events import agreement, group_events
from tr_writer import write, check_draft
from tr_testkit import claim_checker


def test_unknown_incident_is_not_the_development_date():
    event = dict(EVENT_A, lead_ids=[1], importance=4, event_date=None, development_date='2026-12-05')
    def group(row):
        return group_events([lead()], [], generate=generation({'events':[row]}), now=NOW)
    assert group(event)[0]['event_date'] is None
    assert not group(dict(event, development_date=None))
    assert not group(dict(event, event_date='not a date'))
    assert not group({k:v for k,v in event.items() if k != 'event_date'})


def test_report_day_cannot_identify_an_older_undated_incident():
    previous = {'eventId':'evt_old', 'eventDate':None, 'publishedAt':'2026-11-24T12:00:00Z',
                'title':'Unidentified vessel grounded', 'slug':'old'}
    model = generation({'events':[dict(EVENT_A, lead_ids=[1], importance=4, event_id='evt_old',
                                       event_date=None, development_date='2026-12-05')]})
    new = lead()
    new.title = 'A vessel grounded; news archive updated November 24'
    result, = group_events([new], [previous], generate=model, now=NOW)
    assert result['event_id'] != 'evt_old' and result['event_date'] is None


def test_empty_evidence_skips_without_blanking_or_retrying_the_story(world):
    world['verdict'] = {'agrees':True,'sources':[{'id':1,'origin':'Harbor','evidence':[]}]}
    seen = []
    assert world['run'](FakeSite(), gen([dict(EVENT_A,lead_ids=[1])], seen=seen)) == 0
    assert not any(p.startswith('You write') for p in seen)
    assert 'no supporting passages' in world['sent'][0][2] and 'Failed:' not in world['sent'][0][2]


def test_unknown_date_draft_and_normalized_text_are_checked_not_invented():
    data = dict(DRAFT_A, event_date=None, title='Tanker’s crew rescued',
                paragraphs=['“All safe,” says Reuters.'], social={'x':'Tanker’s crew','instagram':'','forum':''})
    draft = write({}, [], [], generate=generation(data))
    assert draft['event_date'] is None
    assert draft['title'] == "Tanker's crew rescued" and draft['social']['x'] == "Tanker's crew"
    check = claim_checker()
    check_draft(draft, [src()], {}, generate=check)
    items = json.loads(block(check.requests[0][0], 'draft'))
    assert 'event_date' not in [i['field'] for i in items]
    assert any(i['value'] == '"All safe," says Reuters.' for i in items)
    for bad in ({k:v for k,v in data.items() if k != 'event_date'}, dict(data,event_date='unknown')):
        with pytest.raises(ValueError, match='event_date'):
            write({}, [], [], generate=generation(bad))


def test_source_passage_ids_not_generated_claims_drive_the_writer_and_rewrite():
    source = src(text='Unrelated refinery opened yesterday. Aster ran aground off Dover. The port is closed.')
    event = {'sources':[{'url':source.url, 'outlet':'Harbor Ledger'}]}
    model = generation({'agrees':True, 'new_facts':True, 'claims':'invented detail',
                        'sources':[{'id':1,'origin':'Harbor Ledger','evidence':[2,3]}]})
    verdict = agreement(event, [source], generate=model)
    rows = json.loads(block(model.requests[0][0], 'sources'))
    assert rows[0]['passages']['2'] == 'Aster ran aground off Dover.'
    for retry in (None,'check facts'):
        writer = generation(DRAFT_A)
        write(event, [source], [], agreement_verdict=verdict, generate=writer, retry_note=retry)
        prompt = writer.requests[0][0]
        assert 'Aster ran aground off Dover.' in prompt and 'The port is closed.' in prompt
        assert 'Harbor Ledger' in prompt and 'Unrelated refinery' not in prompt and 'invented detail' not in prompt
    checker = claim_checker()
    check_draft(DRAFT_A, [source], verdict, generate=checker)
    assert 'Unrelated refinery' in block(checker.requests[0][0], 'sources')


@pytest.mark.parametrize('selection', [None, [], [False], [0], [999], ['1'], 'quote'])
def test_missing_or_forged_passages_do_not_reach_writer(selection):
    model = generation({'agrees':True, 'sources':[{'id':1,'origin':'Reuters','evidence':selection}]})
    with pytest.raises(ValueError, match='evidence'):
        agreement({}, [src()], generate=model)


def test_followup_timeline_reaches_evidence_selection_and_verification(world):
    from test_tr_main import OLDER, _related_site
    site = _related_site()
    site.index_rows[0] = dict(OLDER, eventId='evt_old')
    event = dict(EVENT_A, event_id='evt_old', follow_up_of=OLDER['slug'], event_date='2026-11-20',
                 development_date='2026-12-03', new_development='Talara is released')
    draft = dict(DRAFT_A, event_date='2026-11-20')
    assert world['run'](site, gen([event], drafts=(draft, draft))) == 0
    agreement_prompt = world['agreement_prompts'][0]
    timeline = json.loads(block(agreement_prompt, 'timeline'))
    assert timeline['incident'] == '2026-11-20' and timeline['development'] == '2026-12-03'
    assert timeline['proposed_update'] == 'Talara is released'
    verified = json.loads(block(world['check_prompts'][0], 'timeline'))
    assert verified == {'prior_slug':OLDER['slug'], 'development':'2026-12-03'}


def test_unselected_passage_cannot_justify_an_unrelated_number():
    from tr_gates import _gate_facts
    source = src(text='Ferry Aurora grounded. In other news, a factory hired 76 workers.')
    bad = dict(DRAFT_A, paragraphs=['Aurora rescued 76 crew.'])
    failures, _ = _gate_facts(bad, [source], verdict={'evidence': {source.url: ['Ferry Aurora grounded.']}})
    assert any('76' in failure for failure in failures)


def test_normalized_place_and_outlet_still_match_the_original_evidence():
    from test_tr_events_gates import draft, gate, source
    story = draft(subjects=[{'kind':'place','value':"St. John's"}],
                  paragraphs=["Harbor's News and B differ on whether the channel is closed at St. John's."])
    sources = [source(text='The channel at St. John’s is closed.'),
               source('https://b.com/news', text='The channel at St. John’s is open.')]
    verdict = {'agrees':False, 'required_attributions':['Harbor’s News','B'],
               'sources':[{'url':s.url,'outlet':'publisher'} for s in sources]}
    assert gate(story, sources=sources, agreement_verdict=verdict) == []


def test_editorial_pass_normalizes_before_first_verification_without_a_rewrite(world):
    story = dict(DRAFT_A, summary='Reuters reports Talara’s crew is safe.')
    seen = []
    site = FakeSite()
    assert world['run'](site, gen([EVENT_A], drafts=(story, story), seen=seen)) == 0
    assert len(world['check_prompts']) == 1
    assert site.bodies('/api/trends/stories?dry=1')[0]['summary'] == "Reuters reports Talara's crew is safe."
