"""Replay frozen news through the real Trends desk. No live discovery, site or distribution."""
import io
import json
import tempfile
import unicodedata
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

import trends_main as pipeline
from tr_report import Report
from tr_testkit import Resp

ORIGIN = 'https://desk.invalid'


class LocalSession:
    """Closed transport: serve fixtures and an in-memory dry desk, never fall through to HTTP."""
    def __init__(self, case):
        self.desk = {}
        self.pages = {}
        self.index = []
        self.slugs = set()
        for row in case.get('index', []):
            item = dict(row)
            body = item.pop('body', '')
            if body:
                self.pages[f"{ORIGIN}/trends/{item['slug']}"] = f'<article>{escape(body)}</article>'
            self.index.append(item)
            self.slugs.add(item['slug'])
        for source in case['sources']:
            # A saved page can exercise extraction; plain-text fixtures use a minimal article shell.
            if 'html' in source:
                page = source['html']
            else:
                page = (f'<meta property="article:published_time" content="{escape(source["published"])}">'
                        f'<article><h1>{escape(source["title"])}</h1><p>{escape(source["text"])}</p></article>')
            self.pages[source['url']] = page

    def request(self, method, url, **kwargs):
        if method == 'GET' and url in self.pages:
            return Resp(text=self.pages[url])
        if not url.startswith(ORIGIN + '/'):
            if method == 'GET':
                return Resp(404)
            raise RuntimeError('External requests are disabled in evaluation')
        path = urlsplit(url).path
        query = parse_qs(urlsplit(url).query)
        if path == '/api/trends/desk':
            if method == 'PUT':
                data = json.loads(kwargs['data'])
                if not data['ns'].startswith('dry:'):
                    raise RuntimeError('Refusing non-preview state')
                self.desk[data['ns'], data['key']] = data
                return Resp()
            if method == 'GET':
                ns = query['ns'][0]
                if 'key' in query:
                    value = self.desk.get((ns, query['key'][0]))
                    return Resp(payload=value) if value else Resp(404)
                return Resp(payload={'items':[row for (space, _), row in self.desk.items() if space == ns]})
        if method == 'GET' and path == '/api/trends/spend':
            return Resp(payload={'spentMicros':0})
        if method == 'GET' and path == '/api/trends/stories':
            subjects = set(query.get('subjects', [''])[0].casefold().split(',')) - {''}
            rows = [r for r in self.index if r.get('publishedAt', '') >= query['since'][0] and
                    (not subjects or any(f"{s['kind']}:{s['value']}".casefold() in subjects
                                         for s in r.get('subjects', [])))]
            return Resp(payload={'stories':rows})
        if method == 'POST' and path == '/api/trends/stories' and query == {'dry':['1']}:
            slug = json.loads(kwargs['data'])['slug']
            if slug in self.slugs:
                return Resp(409, {'reason':'duplicate-slug'})
            self.slugs.add(slug)
            return Resp(payload={'ok':True})  # Editorial pass only, not server-side validation.
        if method == 'GET':
            return Resp(404)
        raise RuntimeError('Live site operations are disabled in evaluation')


def normalize_phrase(text):
    folded = unicodedata.normalize('NFKC', text).casefold()
    spaced = ''.join(' ' if unicodedata.category(c).startswith('P') else c for c in folded)
    return ' '.join(spaced.split())


def mismatches(expected, stories):
    errors = []
    if expected['count'] is not None and len(stories) != expected['count']:
        errors.append(f"expected {expected['count']} stories, got {len(stories)}")
    statuses = sorted(s['status'] for s in stories)
    if 'statuses' in expected and sorted(expected['statuses']) != statuses:
        errors.append(f"expected statuses {expected['statuses']}, got {statuses}")
    for key, field in [('event_id','eventId'), ('event_date','eventDate')]:
        if key in expected and not any(s[field] == expected[key] for s in stories):
            errors.append(f'missing {key}: {expected[key]}')
    if 'linked_slug' in expected and not any(r['slug'] == expected['linked_slug'] for s in stories for r in s['related']):
        errors.append('missing link to ' + expected['linked_slug'])
    if 'source_groups' in expected:
        actual = sorted(sorted(source['url'] for source in story['newsSources']) for story in stories)
        if actual != sorted(sorted(group) for group in expected['source_groups']):
            errors.append('wrong incident/source grouping')
    text = ' '.join(f"{s['title']} {s['summary']} {BeautifulSoup(s['contentHtml'], 'html.parser').get_text(' ')}"
                    for s in stories).casefold()
    for phrase in expected.get('must_include', []):
        if phrase.casefold() not in text:
            errors.append(f'missing: {phrase}')
    if groups := expected.get('must_include_any'):
        # Padding keeps matches at word boundaries (e.g. 2 cannot match 12).
        normalized = f' {normalize_phrase(text)} '
        for group in groups:
            if not any(f' {normalize_phrase(phrase)} ' in normalized for phrase in group):
                errors.append(f'missing one of: {group}')
    for phrase in expected.get('must_avoid', []):
        if phrase.casefold() in text:
            errors.append(f'forbidden: {phrase}')
    return errors


def evaluate(case, model):
    """One serial, isolated replay. Prompt and response validation belong to the production code."""
    now = datetime.fromisoformat(case['now'].replace('Z', '+00:00'))
    if not now.tzinfo:
        raise ValueError('case time must include a UTC offset')
    now = now.astimezone(timezone.utc)
    local = LocalSession(case)
    leads = [SimpleNamespace(url=s['url'], title=s['title'], outlet=s['outlet'], date=s['published'][:10],
                             published_at=s['published'], provider='feed', topic='')
             for s in case['sources'] if not s.get('history_only')]
    report, log, stages = Report(dry=True), io.StringIO(), []

    def generate(prompt, task):
        result = model(prompt, task=task)
        # Production normalizes some responses in place. Keep the actual model decision.
        stages.append({'task':task, 'result':deepcopy(result)})
        return result

    # Never call main(): it reads production environment variables and delivers notifications.
    env = {'TRENDS_PUBLISH_SECRET':'fixture-only', 'MARINERADAR_SITE_ORIGIN':ORIGIN}
    with tempfile.TemporaryDirectory(prefix='trends-eval-') as tmp:
        args = SimpleNamespace(out=tmp, topics=pipeline.TOPICS, alert_on_stall=False)
        with patch.object(pipeline, 'discover_leads', return_value=leads), redirect_stdout(log):
            pipeline._run(args, env, local, generate, now, report, 6, budget_clock=lambda: now)
        stories = [json.loads(path.read_text()) for path in sorted(Path(tmp).glob('*.json'))]
    expected = case['expected']
    errors = mismatches(expected, stories)
    if expected.get('stop_before') in {c['task'] for c in model.calls}:
        errors.append('should have stopped before ' + expected['stop_before'])
    if report.failed:
        outcome = 'error'
    elif errors:
        outcome = 'fail'
    else:
        outcome = 'review' if expected['count'] is None else 'pass'
    return {'case':case['id'], 'now':case['now'], 'expected':expected, 'outcome':outcome,
            'mismatches':errors, 'stories':stories, 'failed':report.failed, 'skipped':report.skipped,
            'notices':report.notices, 'log':log.getvalue(), 'stages':stages, 'calls':model.calls}
