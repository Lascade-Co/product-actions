"""Reserve before every paid HTTP attempt; unknown outcomes retain their reservation.

Prices verified 2026-12-05:
https://platform.claude.com/docs/en/about-claude/pricing?v=20261011
https://aistudio.google.com/docs/pricing#gemini-2.5-flash-lite
Gemini 2.5 Flash-Lite: $35/1,000 grounded prompts; text tokens $0.10 input
and $0.40 output per million. Reserve and settle one grounding fee per prompt.
ScrapeCreators defaults to the coordinator-approved conservative public list price:
$47 / 25,000 credits = 1,880 micro-dollars per credit. An optional verified account
rate can override it through SCRAPECREATORS_CREDIT_MICROS.
Search endpoint credit costs (one credit per request) verified at:
https://docs.scrapecreators.com/v1/google/search/
https://docs.scrapecreators.com/v1/reddit/search/
https://docs.scrapecreators.com/v1/tiktok/search/keyword/
https://docs.scrapecreators.com/v2/instagram/reels/search/
https://docs.scrapecreators.com/v1/youtube/search/
The monthly workload test uses the 1,880-micro default; invalid overrides fail closed.
"""
import json
import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

from tr_site import SiteError

CAP_MICROS = 150_000_000
SETTLEMENT_HEADROOM_MICROS = 1_000_000
RESERVATION_CAP_MICROS = CAP_MICROS - SETTLEMENT_HEADROOM_MICROS
SCRAPECREATORS_DEFAULT_CREDIT_MICROS = 1880
SOCIAL_INTERVAL_HOURS = 6
# cron-job.org dispatches every 30 minutes (48/day) plus GitHub's six-hourly fallback (4/day).
RUNS_PER_DAY = 52
SOCIAL_TOPICS = 1
TARGETED_PER_RUN = 1
SWEEP_TOPICS = 3
EXPANSION_PER_DAY = 1
SEARCH_OUTPUT_TOKENS = 512
SEARCH_INPUT_TOKENS = 1024
# Count-token admission bounds include ALL prompt framing and prior-story context.
# (model, max output tokens, max input tokens, calls per UTC day). Output limits leave room for a full
# reply with thinking off; writing is 32/day (16 drafts plus one rewrite each) to keep the month under $149.
TASKS = {
    'grouping': ('claude-haiku-5-5', 4000, 50000, 48),
    'agreement': ('claude-haiku-5-5', 4000, 10000, 60),
    'writing': ('claude-sonnet-5-5', 4000, 12000, 32),
    'draft': ('claude-haiku-5-5', 4000, 50000, 40),
    'expansion': ('claude-haiku-5-5', 2000, 10000, EXPANSION_PER_DAY),
}
# Haiku 5.5 and Sonnet 5.5 think adaptively when `thinking` is omitted, and thinking tokens count toward
# max_tokens. Haiku accepts "disabled" (default effort medium); Sonnet 5.5 rejects "disabled" with a 400 and
# turns thinking off with "between_tools" (no other field, effort high or below; its default high is kept).
# No effort or sampling parameters are sent.
THINKING = {'claude-haiku-5-5': {'type': 'disabled'}, 'claude-sonnet-5-5': {'type': 'between_tools'}}
# Replies whose stop_reason is not one of these are unusable for the task.
COMPLETE_STOPS = (None, 'end_turn', 'stop_sequence')
# Dollars per million tokens numerically equal micro-dollars per token.
MODEL_PRICES = {'claude-haiku-5-5': (0.10, 0.50), 'claude-sonnet-5-5': (2, 10)}

def reserved_input_tokens(tokens):
    """Round up the token estimate plus a 10% reservation margin."""
    return (tokens * 110 + 99) // 100


GEMINI_MODEL = 'gemini-2.5-flash-lite'
GEMINI_GROUNDING_MICROS = 35000
GEMINI_INPUT_PRICE, GEMINI_OUTPUT_PRICE = .10, .40
GEMINI_RESERVE = math.ceil(GEMINI_GROUNDING_MICROS + reserved_input_tokens(SEARCH_INPUT_TOKENS) * GEMINI_INPUT_PRICE
                           + SEARCH_OUTPUT_TOKENS * GEMINI_OUTPUT_PRICE)
PAID_HOSTS = {'api.anthropic.com', 'api.openai.com', 'api.scrapecreators.com', 'generativelanguage.googleapis.com'}
# ScrapeCreators does not charge a credit for these refusals (bad key, no credits, plan/forbidden).
SCRAPECREATORS_UNCHARGED = (401, 402, 403)


class BudgetError(Exception):
    pass


class ClaudeError(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class DailyLimitError(ClaudeError):
    """A task's calls for this UTC day are used up; no request was made. Not a failure."""
    def __init__(self, task):
        self.task = task
        super().__init__(f'daily Claude call ceiling: {task}')


@dataclass
class Reservation:
    id: str
    micros: int
    settled: bool = False


class Budget:
    def __init__(self, site, now=None, cap_micros=CAP_MICROS, clock=None):
        self.site = site
        self._clock = clock if clock is not None else (
            (lambda: now) if now is not None else (lambda: datetime.now(timezone.utc)))
        self.cap_micros = min(cap_micros, RESERVATION_CAP_MICROS)

    @property
    def now(self):
        value = self._clock()
        return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).astimezone(timezone.utc)

    @property
    def month(self):
        # Each paid attempt belongs to its current UTC month, even across a long run.
        return self.now.strftime('%Y-%m')

    def _send(self, endpoint, payload=None):
        try:
            body = json.dumps(payload).encode() if payload is not None else b''
            response = self.site._send('POST' if payload is not None else 'GET', '/api/trends/spend' + endpoint,
                                       body, 'application/json')
            if response.status_code != 200:
                raise BudgetError('monthly cap reached' if response.status_code == 409 else 'spend ledger unavailable')
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError('not an object')
            return data
        except (SiteError, ValueError, TypeError) as exc:
            raise BudgetError('spend ledger unavailable') from exc

    def reserve(self, micros, reservation_id=None):
        if type(micros) is not int or micros <= 0:
            raise BudgetError('reservation must be a positive integer')
        rid = reservation_id or str(uuid.uuid4())
        result = self._send('/reserve', {'id': rid, 'month': self.month, 'micros': micros,
                                        'capMicros': self.cap_micros})
        if result.get('ok') is not True:
            raise BudgetError('reservation refused')
        return Reservation(rid, micros)

    def settle(self, reservation, actual_micros):
        if reservation.settled:
            return
        if type(actual_micros) is not int or actual_micros < 0:
            raise BudgetError('actual cost must be a nonnegative integer')
        # Usage can exceed estimates; record it so subsequent reserves see the true spend.
        self._send('/settle', {'id': reservation.id, 'actualMicros': actual_micros})
        reservation.settled = True

    def spent(self):
        data = self._send('?month=' + self.month)
        if type(data.get('spentMicros')) is not int:
            raise BudgetError('invalid spend ledger')
        return data['spentMicros']


class MeteredSession:
    """The only production transport for paid providers. No implicit retries.

    `paid_request` reserves and consumes one attempt together; public ordinary
    HTTP methods refuse paid hosts. The underlying session has no HTTP retries.
    """
    def __init__(self, session, budget, scrape_credit_micros=None):
        self._session, self.budget = session, budget
        self.scrape_credit_micros = (SCRAPECREATORS_DEFAULT_CREDIT_MICROS
                                    if scrape_credit_micros is None else scrape_credit_micros)
        # Provider -> HTTP status of an uncharged refusal this run; later calls are not sent.
        self.refused = {}

    def _raw(self, method, url, **kwargs):
        if hasattr(self._session, 'request'):
            return self._session.request(method, url, **kwargs)
        return getattr(self._session, method.lower())(url, **kwargs)

    def request(self, method, url, **kwargs):
        if (urlparse(url).hostname or '').lower() in PAID_HOSTS:
            raise BudgetError('paid HTTP refused without a reservation')
        return self._raw(method, url, **kwargs)

    def get(self, url, **kwargs):
        return self.request('GET', url, **kwargs)

    def post(self, url, **kwargs):
        return self.request('POST', url, **kwargs)

    def count_tokens(self, payload, headers):
        # Anthropic documents token counting as free. It has no inference output.
        # Thinking is off for every task, so it does not change the input count; leaving it out keeps the
        # free count independent of thinking options the count endpoint may not take.
        response = self._raw('POST', 'https://api.anthropic.com/v1/messages/count_tokens',
                             json={k: v for k, v in payload.items() if k not in ('max_tokens', 'thinking')},
                             headers=headers, timeout=30)
        # A count failure is an Anthropic problem, not a ledger one: skip the step, no paid call is made.
        if response.status_code != 200:
            raise ClaudeError(f'token-count-unavailable:HTTP {response.status_code}')
        try:
            tokens = response.json().get('input_tokens')
        except (ValueError, AttributeError):
            tokens = None
        if type(tokens) is not int or tokens < 0:
            raise ClaudeError('token-count-unavailable:invalid')
        return tokens

    def paid_request(self, provider, method, url, *, input_tokens=None, **kwargs):
        host = (urlparse(url).hostname or '').lower()
        expected = {'scrapecreators': 'api.scrapecreators.com', 'gemini': 'generativelanguage.googleapis.com',
                    'claude': 'api.anthropic.com'}
        if expected.get(provider) != host:
            raise BudgetError('provider host mismatch')
        path = urlparse(url).path
        if provider == 'scrapecreators':
            if method.upper() != 'GET' or path not in {
                '/v1/google/search', '/v1/reddit/search', '/v1/tiktok/search/keyword',
                '/v2/instagram/reels/search', '/v1/youtube/search',
            }:
                raise BudgetError('unpriced ScrapeCreators endpoint')
            if type(self.scrape_credit_micros) is not int or self.scrape_credit_micros <= 0:
                raise BudgetError('ScrapeCreators credit rate must be a positive integer')
            # Every supported search endpoint costs one credit; no extras/pagination.
            reserve = self.scrape_credit_micros
        elif provider == 'gemini':
            if method.upper() != 'POST' or path != f'/v1beta/models/{GEMINI_MODEL}:generateContent':
                raise BudgetError('unpriced Gemini model')
            payload = kwargs.get('json', {})
            if payload.get('generationConfig', {}).get('maxOutputTokens') != SEARCH_OUTPUT_TOKENS:
                raise BudgetError('Gemini output limit required')
            if len(json.dumps(payload, ensure_ascii=False).encode()) > SEARCH_INPUT_TOKENS:
                raise BudgetError('Gemini prompt exceeds reserved byte bound')
            reserve = GEMINI_RESERVE
        else:
            if method.upper() != 'POST' or path != '/v1/messages':
                raise BudgetError('unpriced Claude endpoint')
            payload = kwargs.get('json', {})
            model = payload.get('model')
            if model not in MODEL_PRICES or type(input_tokens) is not int:
                raise BudgetError('Claude token count and priced model required')
            ip, op = MODEL_PRICES[model]
            reserve = math.ceil(reserved_input_tokens(input_tokens) * ip + payload['max_tokens'] * op)
        reservation = self.budget.reserve(reserve)
        kwargs.setdefault('timeout', 30)
        kwargs['allow_redirects'] = False  # a redirected paid call needs its own reservation
        response = self._raw(method, url, **kwargs)
        if response.status_code == 200:
            actual = reserve
            if provider == 'scrapecreators':
                credits = response.json().get('credits_charged')
                if type(credits) is int and credits in (0, 1):
                    actual = credits * self.scrape_credit_micros
            elif provider == 'claude':
                usage = response.json().get('usage', {})
                if type(usage.get('input_tokens')) is int and type(usage.get('output_tokens')) is int:
                    actual = math.ceil(usage['input_tokens'] * ip + usage['output_tokens'] * op)
            elif provider == 'gemini':
                usage = response.json().get('usageMetadata', {})
                if type(usage.get('promptTokenCount')) is int and type(usage.get('candidatesTokenCount')) is int:
                    actual = math.ceil(GEMINI_GROUNDING_MICROS + usage['promptTokenCount'] * GEMINI_INPUT_PRICE +
                                       (usage['candidatesTokenCount'] + usage.get('thoughtsTokenCount', 0)) * GEMINI_OUTPUT_PRICE)
            self.budget.settle(reservation, actual)
        elif provider == 'scrapecreators' and response.status_code in SCRAPECREATORS_UNCHARGED:
            # A refused request is not charged: release the reservation instead of keeping it spent.
            self.budget.settle(reservation, 0)
            self.refused.setdefault(provider, response.status_code)
        # Other non-200 and unknown outcomes keep the full reservation.
        return response


class ClaudeClient:
    def __init__(self, session, key, desk=None):
        self.session, self.key, self.desk = session, key, desk
        self.calls = {}

    def generate_json(self, prompt, task='writing'):
        if task not in TASKS:
            raise ClaudeError('unknown Claude task')
        model, output, max_input, daily = TASKS[task]
        now = self.session.budget.now
        count_key = now.strftime('%Y-%m-%d') + ':' + task
        count = self.desk.get('calls', count_key, 0) if self.desk else self.calls.get(count_key, 0)
        if count >= daily:
            raise DailyLimitError(task)
        headers = {'x-api-key': self.key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'}
        payload = {'model': model, 'max_tokens': output, 'thinking': dict(THINKING[model]),
                   'system': ('Return only one compact, valid JSON object matching the requested fields. '
                              'Escape quotes, backslashes and line breaks inside strings. '
                              'No Markdown fences, commentary or trailing commas.'),
                   'messages': [{'role': 'user', 'content': prompt}]}
        try:
            tokens = self.session.count_tokens(payload, headers)
            # Only the writer knows which source excerpts can be shortened safely. Recount once,
            # before consuming a daily slot or reserving money; never retry a paid request here.
            if tokens > max_input and task == 'writing' and callable(getattr(prompt, 'compact', None)):
                compact = prompt.compact()
                if not isinstance(compact, str) or not compact.strip():
                    raise ClaudeError('invalid compact prompt')
                payload['messages'] = [{'role': 'user', 'content': compact}]
                tokens = self.session.count_tokens(payload, headers)
            if tokens > max_input:
                raise ClaudeError('prompt exceeds task token bound')
            # Persist before sending; a crash can lose capacity but cannot overspend it.
            if self.desk:
                self.desk.put('calls', count_key, count + 1)
            else:
                self.calls[count_key] = count + 1
            response = self.session.paid_request('claude', 'POST', 'https://api.anthropic.com/v1/messages',
                                                 input_tokens=tokens, headers=headers, json=payload)
            if response.status_code != 200:
                raise ClaudeError(f'Claude HTTP {response.status_code}')
            result = response.json()
            # Check why generation stopped before reading content: a refusal or a cut-off reply is unusable.
            stop = result.get('stop_reason')
            if stop == 'refusal':
                category = (result.get('stop_details') or {}).get('category')
                raise ClaudeError('refusal' + (f':{category}' if category else ''))
            if stop not in COMPLETE_STOPS:
                raise ClaudeError(f'incomplete-response:{stop}')
            text = ''.join(block.get('text', '') for block in result.get('content', []) if block.get('type') == 'text').strip()
            if text.startswith('```'):
                text = text.partition('\n')[2].rsplit('```', 1)[0].strip()
            if not text:
                raise ClaudeError('empty-response')
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ClaudeError('invalid-json') from exc
            if not isinstance(parsed, dict):
                raise ClaudeError('invalid-json')
            return parsed
        except (ClaudeError, BudgetError):
            raise
        except Exception as exc:
            raise ClaudeError(type(exc).__name__) from exc


_client = None


def configure(client):
    global _client
    _client = client


def generate_json(prompt, task='writing'):
    if _client is None:
        raise ClaudeError('metered Claude client has not been configured')
    return _client.generate_json(prompt, task=task)


def monthly_worst_case(scrape_credit_micros):
    """31-day no-cache workload bound. Daily Claude counts include draft rewrites.

    Gemini 2.5 Flash-Lite uses a bounded per-prompt grounding fee plus tokens.
    The ledger limits reservations; actual overruns are still recorded.
    The workload test uses the conservative 1,880-micro public list-price default;
    account-specific overrides should be checked with their verified rate.
    """
    from tr_news import RETRIES
    from tr_desk import DUE_TOLERANCE
    attempts = RETRIES + 1
    # A six-hour stage may fire up to DUE_TOLERANCE early, but its recorded slots stay one interval apart,
    # so a month holds at most ceil((month + tolerance) / interval) runs of it.
    tolerance = DUE_TOLERANCE.total_seconds() / 60
    sweeps = math.ceil((31 * 24 * 60 + tolerance) / (6 * 60))
    socials = math.ceil((31 * 24 * 60 + tolerance) / (SOCIAL_INTERVAL_HOURS * 60))
    result = {'days': 31, 'search_attempts': attempts, 'sweeps': sweeps}
    for task, (model, output, inputs, daily) in TASKS.items():
        ip, op = MODEL_PRICES[model]
        result[task + '_micros'] = 31 * daily * math.ceil(reserved_input_tokens(inputs) * ip + output * op)
    result['sweep_micros'] = sweeps * SWEEP_TOPICS * attempts * (GEMINI_RESERVE + scrape_credit_micros)
    result['targeted_micros'] = 31 * RUNS_PER_DAY * TARGETED_PER_RUN * attempts * scrape_credit_micros
    result['social_micros'] = socials * SOCIAL_TOPICS * 4 * attempts * scrape_credit_micros
    result['total_micros'] = sum(value for key, value in result.items() if key.endswith('_micros'))
    return result
