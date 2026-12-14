import json
from unittest.mock import patch

import pytest

from tr_budget import ClaudeError, TASKS
from tr_eval_model import EvalModel


def reply(content='{"good": true}', finish='stop'):
    return json.dumps({'choices': [{'message': {'content': content}, 'finish_reason': finish}],
                       'usage': {'prompt_tokens': 20, 'completion_tokens': 5, 'extra': 'private'}}).encode()


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setenv('ANTHROPIC_AUTH_TOKEN', 'fake-token')
    with patch('http.client.HTTPConnection') as connection:
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = reply()
        yield connection


def test_direct_chat_request_and_draft_only_override(gateway, tmp_path):
    model = EvalModel('claude', tmp_path, verifier='codex', timeout=17)
    for task, expected in [('writing', TASKS['writing'][0]), ('draft', 'gpt-6.3-astra'),
                           ('agreement', TASKS['agreement'][0])]:
        assert model('story', task) == {'good': True}
        gateway.assert_called_with('127.0.0.1', 8317, timeout=17)
        args, kwargs = gateway.return_value.request.call_args
        assert args == ('POST', '/v1/chat/completions')
        assert kwargs['headers']['Authorization'] == 'Bearer fake-token'
        body = json.loads(kwargs['body'])
        assert body['model'] == expected
        assert body['max_tokens'] == TASKS[task][1]
        assert 'tools' not in body
        system, user = body['messages']
        assert system['role'] == 'system' and 'valid JSON object' in system['content']
        assert user == {'role': 'user', 'content': 'story'}
        call = model.calls[-1]
        assert (call['task'], call['model'], call['cached']) == (task, expected, False)
        assert call['elapsed'] >= 0
        assert call['usage'] == {'prompt_tokens': 20, 'completion_tokens': 5}
    assert 'fake-token' not in json.dumps(model.calls)


@pytest.mark.parametrize('verifier', [None, 'codex', 'custom'])
def test_hybrid_reuses_existing_routes_and_cache(gateway, tmp_path, verifier):
    hybrid = EvalModel('hybrid', tmp_path, verifier=verifier, offline=True)
    for task in TASKS:
        route = 'codex' if task == 'grouping' else 'claude'
        if task == 'draft' and verifier:
            route = verifier
        original = EvalModel(route, tmp_path)
        original('story', task)
        assert hybrid('story', task) == {'good': True}
        assert hybrid.calls[-1]['model'] == original.calls[-1]['model']
        assert hybrid.calls[-1]['cached']


def test_replay_without_credentials_and_precise_misses(gateway, tmp_path, monkeypatch):
    gateway.return_value.getresponse.return_value.read.return_value = reply('```json\n{"x": 3}\n```')
    assert EvalModel('custom', tmp_path)('private prompt') == {'x': 3}
    cache, = tmp_path.iterdir()
    assert 'private prompt' not in cache.read_text() and 'fake-token' not in cache.read_text()
    monkeypatch.delenv('ANTHROPIC_AUTH_TOKEN')
    offline = EvalModel('custom', tmp_path, offline=True)
    assert offline('private prompt') == {'x': 3}
    assert offline.calls[0]['cached']
    with pytest.raises(ClaudeError, match='offline'):
        offline('changed')
    with pytest.raises(ClaudeError, match='offline'):
        offline('private prompt', 'grouping')
    with pytest.raises(ClaudeError, match='offline'):
        EvalModel('other', tmp_path, offline=True)('private prompt')
    with pytest.raises(ClaudeError, match='token'):
        EvalModel('custom', tmp_path)('missing')
    gateway.assert_called_once()


def test_gateway_length_stop_uses_production_retry_path(gateway, tmp_path):
    from trends_main import retry_checks
    model = EvalModel('claude', tmp_path)
    gateway.return_value.getresponse.return_value.read.side_effect = [reply('{', 'length'),reply('{"events":[]}')]
    assert retry_checks(model)('group', task='grouping') == {'events': []}
    assert model.calls[0]['error'] == 'incomplete-response:max_tokens'
    assert len(model.calls) == 2


def test_overlapping_evaluations_keep_one_replayable_answer(tmp_path):
    first = EvalModel('claude', tmp_path)
    second = EvalModel('hybrid', tmp_path)
    def overlapping(*args):
        with patch('tr_eval_model._request', return_value=reply('{"choice":"fast"}')):
            assert second('same', 'writing') == {'choice':'fast'}
        return reply('{"choice":"slow"}')
    with patch('tr_eval_model._request', side_effect=overlapping):
        result = first('same', 'writing')
    assert result == {'choice':'fast'}
    assert EvalModel('claude', tmp_path, offline=True)('same', 'writing') == result
    assert len(list(tmp_path.iterdir())) == 1


def test_refresh_replaces_previous_result(gateway, tmp_path):
    EvalModel('codex', tmp_path)('story')
    gateway.return_value.getresponse.return_value.read.return_value = reply('{"updated": true}')
    EvalModel('codex', tmp_path, refresh=True)('story')
    assert EvalModel('codex', tmp_path, offline=True)('story') == {'updated': True}
    assert gateway.call_count == 2


@pytest.mark.parametrize('status,raw', [(307, b'private'), (200, b'private'), (200, b'{}'),
                                        (200, reply('[]')), (200, reply('private')),
                                        (200, reply('{}', 'length')), (200, reply(None)),
                                        (200, TimeoutError('private fake-token'))])
def test_gateway_errors_are_safe_and_not_cached(gateway, tmp_path, status, raw):
    response = gateway.return_value.getresponse.return_value
    response.status = status
    response.read.side_effect = [raw]
    model = EvalModel('claude', tmp_path)
    with pytest.raises(ClaudeError) as exc:
        model('private prompt')
    assert model.calls[0]['error'] == exc.value.reason
    assert 'private' not in json.dumps(model.calls) and 'fake-token' not in json.dumps(model.calls)
    assert not list(tmp_path.iterdir())
    gateway.return_value.request.assert_called_once()
    gateway.return_value.close.assert_called_once()
