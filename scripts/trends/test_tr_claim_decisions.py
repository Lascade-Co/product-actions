import json

import pytest

from test_tr_claim_verification import block
from test_tr_events import generation, src
from test_tr_main import DRAFT_A, EVENT_A, OLDER, OLDER_TEXT, _related_site, gen, world
from test_tr_site import client, FakeResponse
from tr_writer import check_draft


def decide(rows):
    return check_draft({'title': 'Tanker fire', 'paragraphs': ['Two rescued.']}, [src()], {},
                       generate=generation({'claims': rows}))


TITLE = {'field': 'title', 'status': 'supported', 'reason': 'Supported in substance, no issue.'}
BODY = {'field': 'paragraphs[0]', 'status': 'supported'}


def test_supported_comment_is_not_a_rejection():
    assert decide([TITLE, BODY]) == {'supported': True, 'unsupported': []}


@pytest.mark.parametrize('status', ['unsupported', 'insufficient_evidence'])
def test_each_claim_must_pass_even_within_the_same_field(status):
    verdict = decide([TITLE, BODY, {'field': 'paragraphs[0]', 'status': status, 'reason': 'Count not established'}])
    assert not verdict['supported'] and len(verdict['unsupported']) == 1
    assert status in verdict['unsupported'][0] and 'Count not established' in verdict['unsupported'][0]


@pytest.mark.parametrize('rows', [[], [TITLE], [BODY, BODY], [TITLE, BODY, {'field':'extra','status':'supported'}],
                                  [TITLE, dict(BODY, status='unclear')], [TITLE, dict(BODY, status='unsupported')]])
def test_incomplete_or_malformed_decisions_cannot_publish(rows):
    with pytest.raises(ValueError, match='claim'):
        decide(rows)


def test_every_factual_field_is_required():
    gen_check = generation({'claims': [TITLE, BODY]})
    with pytest.raises(ValueError):
        check_draft(DRAFT_A, [src()], {}, generate=gen_check)
    assert set(json.loads(block(gen_check.requests[0][0], 'draft'))) == {
        'title','summary','event_date','paragraphs[0]','paragraphs[1]','subjects[0]','subjects[1]',
        'social.x','social.instagram','social.forum'}


def test_previous_article_body_not_sidebar_or_recommendations():
    page = '<article><header><h1>Title</h1></header><div class="td-content"><p>Earlier report</p></div><aside>Other incident</aside></article>'
    site, _ = client(FakeResponse(200, text=page))
    assert site.story_text('prior') == 'Title Earlier report'


def test_linked_history_reaches_both_checks_separate_from_current_sources(world):
    site = _related_site()
    site.related.append({'slug': 'unlinked', 'title': 'Unrelated'})
    site.pages['unlinked'] = 'This text is unrelated.'
    draft = dict(DRAFT_A, paragraphs=[f'Reuters reports the [earlier detention](https://www.marineradar.com/trends/{OLDER["slug"]}).'])
    world['draft_checks'] = [{'supported': False, 'unsupported':['Check wording']}, {'supported':True}]
    assert world['run'](site, gen([dict(EVENT_A, follow_up_of=OLDER['slug'])], drafts=(draft, draft))) == 0
    assert len(world['check_prompts']) == 2
    for prompt in world['check_prompts']:
        history = json.loads(block(prompt, 'history'))
        assert history == [{'slug':OLDER['slug'], 'title':OLDER['title'], 'text':OLDER_TEXT}]
        assert OLDER_TEXT not in block(prompt, 'sources') and 'This text is unrelated.' not in prompt
