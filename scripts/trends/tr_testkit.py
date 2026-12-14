"""Shared fake HTTP session and model responses for Trends tests."""
import html
import json
import re


def claim_response(prompt, issues=()):
    fields = json.loads(html.unescape(re.search(r'<draft>(.*?)</draft>', prompt, re.S)[1]))
    claims = [{'id': item['id'], 'status': 'supported'} for item in fields]
    if issues:
        first = next(item['id'] for item in fields if item['field'] == 'paragraphs[0]')
        claims.extend({'id': first, 'status': 'unsupported', 'reason': issue} for issue in issues)
    return {'claims': claims}


def claim_checker(*issues):
    def check(prompt, **kw):
        check.requests.append((prompt, kw))
        return claim_response(prompt, issues)
    check.requests = []
    return check


class Resp:
    def __init__(self, status=200, payload=None, headers=None, text=""):
        self.status_code = status
        self._p = payload if payload is not None else {}
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._p


class Fake:
    """Routes by URL substring; a value may be a Resp, a list of Resps, or an exception."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def _go(self, method, url, **kw):
        self.calls.append((method, url, kw))
        for frag, v in self.routes.items():
            if frag in url:
                if isinstance(v, list):
                    v = v.pop(0) if len(v) > 1 else v[0]
                if isinstance(v, Exception):
                    raise v
                return v
        return Resp(404)

    def get(self, url, **kw):
        return self._go("get", url, **kw)

    def post(self, url, **kw):
        return self._go("post", url, **kw)
