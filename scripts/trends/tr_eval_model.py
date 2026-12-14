"""Local-only generate_json replacement. Never configure the production client."""
import hashlib
import http.client
import json
import os
import tempfile
import time
from pathlib import Path

from tr_budget import ClaudeError, TASKS


SYSTEM = ('Return only one compact, valid JSON object matching the requested fields. '
          'Escape quotes, backslashes and line breaks inside strings. '
          'No Markdown fences, commentary or trailing commas.')


def _request(body, timeout):
    token = os.environ.get('ANTHROPIC_AUTH_TOKEN')
    if not token:
        raise ClaudeError('missing local gateway token (ANTHROPIC_AUTH_TOKEN)')
    # Direct socket: no environment proxies, netrc, automatic redirects or retries.
    conn = http.client.HTTPConnection('127.0.0.1', 8317, timeout=timeout)
    try:
        conn.request('POST', '/v1/chat/completions', body=body,
                     headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            raise ClaudeError(f'local gateway HTTP {response.status}')
        return response.read()
    except TimeoutError:
        raise ClaudeError('local gateway timeout') from None
    except (OSError, http.client.HTTPException, ValueError):
        raise ClaudeError('local gateway transport error') from None
    finally:
        conn.close()


def _parse(raw, call):
    try:
        data = json.loads(raw)
        usage = data.get('usage')
        if isinstance(usage, dict):
            call['usage'] = {k: usage[k] for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                             if type(usage.get(k)) is int and usage[k] >= 0}
        choice = data['choices'][0]
        message = choice['message']
        if message.get('refusal'):
            raise ClaudeError('refusal')
        if choice.get('finish_reason') == 'length':
            raise ClaudeError('incomplete-response:max_tokens')
        if choice.get('finish_reason') not in (None, 'stop') or message.get('tool_calls'):
            raise ClaudeError('incomplete-response')
        text = message['content'].strip()
        if text.startswith('```'):
            text = text.partition('\n')[2].rsplit('```', 1)[0].strip()
        if not text:
            raise ClaudeError('empty-response')
        result = json.loads(text)
        if not isinstance(result, dict):
            raise ClaudeError('invalid-json')
        return result
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise ClaudeError('invalid-json') from None


def _cached_result(path):
    result = json.loads(path.read_bytes())
    if not isinstance(result, dict):
        raise ClaudeError('invalid cache entry')
    return result


def _store(path, result, refresh):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staging = Path(tmp.name)
        try:
            tmp.write(json.dumps(result, allow_nan=False).encode())
            tmp.close()
            if refresh:
                staging.replace(path)
            else:
                # Publish a complete response without overwriting an overlapping run's answer.
                # Both callers must continue from the same response for offline replay.
                try:
                    os.link(staging, path)
                except FileExistsError:
                    return _cached_result(path)
            return result
        finally:
            staging.unlink(missing_ok=True)


class EvalModel:
    def __init__(self, provider, cache_dir, *, verifier=None, offline=False, refresh=False, timeout=120):
        self.provider = provider
        self.verifier = verifier
        self.cache_dir = Path(cache_dir)
        self.offline = offline
        self.refresh = refresh
        self.timeout = timeout
        self.calls = []

    def __call__(self, prompt, task='writing') -> dict:
        start = time.monotonic()
        provider = self.verifier if task == 'draft' and self.verifier else self.provider
        if provider == 'hybrid':
            provider = 'codex' if task == 'grouping' else 'claude'
        call = {'task': task, 'model': provider, 'cached': False}
        self.calls.append(call)
        try:
            if task not in TASKS:
                raise ClaudeError('unknown Claude task')
            default, output, _, _ = TASKS[task]
            call['model'] = {'claude': default, 'codex': 'gpt-6.3-astra'}.get(provider, provider)
            payload = {'model': call['model'], 'max_tokens': output,
                       'messages': [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': prompt}]}
            body = json.dumps(payload, sort_keys=True).encode()
            key = hashlib.sha256(task.encode() + b'\0' + body).hexdigest()
            path = self.cache_dir / (key + '.json')
            if not self.refresh and path.is_file():
                result = _cached_result(path)
                call['cached'] = True
                return result
            if self.offline:
                raise ClaudeError('offline cache miss')
            result = _parse(_request(body, self.timeout), call)
            return _store(path, result, self.refresh)
        except ClaudeError as exc:
            call['error'] = exc.reason
            raise
        except (OSError, ValueError, RecursionError):
            call['error'] = 'local cache error'
            raise ClaudeError(call['error']) from None
        finally:
            call['elapsed'] = round(time.monotonic() - start, 4)
