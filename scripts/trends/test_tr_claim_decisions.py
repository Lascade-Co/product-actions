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


TITLE = {'id': 1, 'status': 'supported', 'reason': 'Supported in substance, no issue.'}
BODY = {'id': 2, 'status': 'supported'}


def test_supported_comment_is_not_a_rejection():
    assert decide([TITLE, BODY]) == {'supported': True, 'unsupported': []}


@pytest.mark.parametrize('status', ['unsupported', 'insufficient_evidence'])
def test_each_claim_must_pass_even_within_the_same_field(status):
    verdict = decide([BODY, TITLE, {'id': 2, 'status': status, 'reason': 'Count not established'}])
    assert verdict['unsupported'][0].startswith('paragraphs[0]:')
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
    items = json.loads(block(gen_check.requests[0][0], 'draft'))
    assert [item['id'] for item in items] == list(range(1, 11))
    assert {item['field'] for item in items} == {
        'title','summary','event_date','paragraphs[0]','paragraphs[1]','subjects[0]','subjects[1]',
        'social.x','social.instagram','social.forum'}


@pytest.mark.parametrize('bad', [True, 0, -1, 3, 1.0, '1', None])
def test_invalid_ids_never_pass(bad):
    with pytest.raises(ValueError, match='claim'):
        decide([dict(TITLE, id=bad), BODY])


def test_malformed_response_rechecks_same_draft_once(world, capsys):
    world['draft_checks'] = [{'claims': [{'field':'private-untrusted-field', 'status':'supported'}]}]
    writes = []
    site = _related_site()
    assert world['run'](site, gen([EVENT_A], seen=writes)) == 0
    checks = world['check_prompts']
    assert len(checks) == 2 and block(checks[0], 'draft') == block(checks[1], 'draft')
    assert len([p for p in writes if p.startswith('You write')]) == 1
    assert site.bodies('/api/trends/stories?dry=1')
    log = capsys.readouterr().out
    assert 'claim_validation' in log and 'missing id' in log and 'private-untrusted-field' not in log


def test_repeated_invalid_checks_are_verifier_failures_not_editorial_rejections(world):
    world['draft_checks'] = [{'claims': []}, {'claims': [TITLE]}]
    site = _related_site()
    assert world['run'](site, gen([EVENT_A]), argv=['--live']) == 0
    assert len(world['check_prompts']) == 2 and not site.posts('/api/trends/stories')
    assert 'verifier: claim check missing ids' in world['sent'][0][2]
    event, = [row['value'] for (ns, _), row in site.desk.items() if ns == 'event']
    assert event['needs_publish'] and not event.get('rejected')


def test_malformed_transport_and_missing_ids_share_one_retry(capsys):
    from tr_budget import ClaudeError
    from trends_main import retry_checks
    calls = []
    def broken(prompt, task):
        calls.append(task)
        if len(calls) == 1:
            raise ClaudeError('invalid-json')
        return {'claims': [TITLE]}
    with pytest.raises(ValueError, match='missing ids: 2'):
        check_draft({'title':'A','summary':'B'}, [src()], {}, generate=retry_checks(broken))
    assert calls == ['draft','draft']
    log = capsys.readouterr().out
    assert 'invalid-json' in log and 'missing ids: 2' in log


def test_repaired_coverage_cannot_erase_valid_negative():
    replies = iter([{'claims':[dict(TITLE, status='unsupported', reason='Wrong vessel')]},
                    {'claims':[TITLE, BODY]}])
    result = check_draft({'title':'A','summary':'B'}, [src()], {}, generate=lambda *a, **k: next(replies))
    assert not result['supported'] and 'Wrong vessel' in result['unsupported'][0]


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
