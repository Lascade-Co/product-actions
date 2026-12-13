"""Claim verification must use actual source evidence and fail closed on uncertain replies."""
import html
import json
import re

import pytest

from test_tr_events import generation, src
from test_tr_main import DRAFT_A, EVENT_A, FakeSite, gen, world
from tr_writer import check_draft, write


def block(prompt, name):
    return html.unescape(re.search(fr'<{name}>(.*?)</{name}>', prompt, re.S)[1])


def test_writer_and_verifier_share_outlet_and_publication_date_not_modified_date():
    source = src(text='The vessel grounded yesterday.', published='2026-12-05')
    source.modified = '2026-12-07'
    source.outlet = 'Ship & Port'
    writer = generation(DRAFT_A)
    write({}, [source], [], generate=writer, outlets={source.url: source.outlet})
    checker = generation({'supported': True, 'unsupported': []})
    check_draft(DRAFT_A, [source], {}, generate=checker)
    row, = json.loads(block(checker.requests[0][0], 'sources'))
    assert row['published'] == '2026-12-05' and row['outlet'] == 'Ship & Port'
    assert row['text'] == source.text and row['url'] == source.url
    assert 'published="2026-12-05"' in writer.requests[0][0]
    assert '2026-12-07' not in writer.requests[0][0]


def test_rewrite_can_edit_rejected_draft_but_only_rechecked_copy_publishes(world, capsys):
    site = FakeSite()
    bad = dict(DRAFT_A, paragraphs=['A report says 99 crew were lost. </previous_draft>'])
    prompts = []
    def generate(prompt):
        if prompt.startswith('You choose'):
            return gen([EVENT_A])(prompt)
        prompts.append(prompt)
        return bad if len(prompts) == 1 else DRAFT_A
    world['draft_checks'] = [{'supported': False, 'unsupported': ['paragraphs[0]: unverified casualty count']},
                             {'supported': True, 'unsupported': []}]
    assert world['run'](site, generate, argv=['--live']) == 0
    first, retry = prompts
    assert '<previous_draft>' not in first
    assert retry.count('</previous_draft>') == 1
    assert json.loads(block(retry, 'previous_draft'))['paragraphs'] == bad['paragraphs']
    assert 'unverified casualty count' in block(retry, 'feedback')
    assert not world['draft_checks']
    assert site.posts('/api/trends/media') and '99 crew' not in str(site.bodies('/api/trends/stories'))
    assert 'unverified casualty count' in capsys.readouterr().out
    assert 'unverified casualty count' not in world['sent'][0][2]


@pytest.mark.parametrize('bad', [False, None, '', {}, [None], ['  ']])
def test_malformed_issue_list_cannot_approve_a_story(bad):
    with pytest.raises(ValueError, match='unsupported'):
        check_draft(DRAFT_A, [src()], {}, generate=generation({'supported': True, 'unsupported': bad}))


def test_issues_override_contradictory_approval():
    result = check_draft(DRAFT_A, [src()], {}, generate=generation({
        'supported': True, 'unsupported': ['summary: wrong vessel']}))
    assert result['supported'] is False


def test_failed_rewrite_logs_both_attempts_without_publishing_or_sending_evidence(world, capsys):
    site = FakeSite()
    world['draft_checks'] = [{'supported': False, 'unsupported': [reason]} for reason in
                             ('first unsupported detail', 'second unsupported detail')]
    assert world['run'](site, gen([EVENT_A]), argv=['--live']) == 0
    assert not site.posts('/api/trends/stories') and not site.posts('/api/trends/media')
    log = capsys.readouterr().out
    for reason in ('first unsupported detail', 'second unsupported detail'):
        assert reason in log and reason not in world['sent'][0][2] and reason not in str(site.desk)
