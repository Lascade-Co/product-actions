import json
from datetime import datetime, timezone
import pytest
import requests
from tr_site import SiteClient
from tr_testkit import Fake, Resp

NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)


def setup(routes=None, cap=150_000_000):
    from tr_budget import Budget, MeteredSession
    ledger = Fake(routes or {'/reserve': Resp(payload={'ok': True, 'spentMicros': 1000}), '/settle': Resp(), '/spend?': Resp(payload={'spentMicros': 1000})})
    ledger.request = ledger._go
    budget = Budget(SiteClient(ledger, 'https://site.test', 'test'), NOW, cap_micros=cap)
    raw = Fake({'scrapecreators': Resp(payload={'results': []}), 'count_tokens': Resp(payload={'input_tokens': 100}), 'anthropic': Resp(payload={'content': [{'type': 'text', 'text': '{"ok": true}'}], 'usage': {'input_tokens': 100, 'output_tokens': 10}})})
    return budget, MeteredSession(raw, budget, scrape_credit_micros=1000), ledger, raw


def test_reserve_settle_uses_shared_ledger_and_idempotent_id():
    budget, _, ledger, _ = setup()
    reservation = budget.reserve(3000, reservation_id='same')
    budget.settle(reservation, 900)
    budget.settle(reservation, 900)
    bodies = [json.loads(call[2]['data']) for call in ledger.calls]
    assert bodies[0] == {'id': 'same', 'month': '2026-12', 'micros': 3000, 'capMicros': 149000000}
    assert bodies[1] == {'id': 'same', 'actualMicros': 900}
    assert len(bodies) == 2


@pytest.mark.parametrize('requested, expected', [(None, 149_000_000), (150_000_000, 149_000_000),
                                                (200_000_000, 149_000_000), (5000, 5000)])
def test_reservation_cap_keeps_settlement_headroom_and_honors_lower_caps(requested, expected):
    from tr_budget import Budget, CAP_MICROS
    _, _, ledger, _ = setup()
    options = {} if requested is None else {'cap_micros': requested}
    budget = Budget(SiteClient(ledger, 'https://site.test', 'test'), NOW, **options)
    budget.reserve(1000)
    assert CAP_MICROS == 150_000_000
    assert json.loads(ledger.calls[0][2]['data'])['capMicros'] == expected


def test_near_admission_cap_stops_paid_calls_but_records_actual_overrun_once():
    from tr_budget import BudgetError
    budget, metered, ledger, raw = setup(cap=150_000_000)
    spent = 148_999_000
    reservations = {}
    settlements = []

    def ledger_request(method, url, **kwargs):
        nonlocal spent
        body = json.loads(kwargs['data']) if kwargs.get('data') else {}
        if url.endswith('/reserve'):
            if spent + body['micros'] > body['capMicros']:
                return Resp(409, payload={'ok': False, 'spentMicros': spent})
            reservations[body['id']] = body['micros']
            spent += body['micros']
            return Resp(payload={'ok': True, 'spentMicros': spent})
        if url.endswith('/settle'):
            settlements.append(body)
            spent += body['actualMicros'] - reservations[body['id']]
            return Resp()
        return Resp(payload={'spentMicros': spent})

    ledger.request = ledger_request
    reservation = budget.reserve(1000, reservation_id='last-call')
    assert budget.spent() == 149_000_000
    with pytest.raises(BudgetError, match='cap'):
        metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert raw.calls == []
    budget.settle(reservation, 251_000)
    budget.settle(reservation, 251_000)
    assert settlements == [{'id': 'last-call', 'actualMicros': 251_000}]
    assert budget.spent() == 149_250_000
    with pytest.raises(BudgetError, match='cap'):
        metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert raw.calls == []


@pytest.mark.parametrize('response', [Resp(409, payload={'ok': False}), Resp(503), requests.Timeout('unknown')])
def test_cap_or_unreachable_ledger_stops_paid_request(response):
    from tr_budget import BudgetError
    _, metered, _, raw = setup({'/reserve': response})
    with pytest.raises(BudgetError):
        metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert raw.calls == []


def test_unreserved_paid_calls_refused_and_timeout_keeps_full_reservation():
    from tr_budget import BudgetError
    _, metered, ledger, raw = setup()
    with pytest.raises(BudgetError):
        metered.get('https://api.scrapecreators.com/v1/google/search')
    raw.routes['scrapecreators'] = requests.Timeout('unknown')
    with pytest.raises(requests.Timeout):
        metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert len(ledger.calls) == 1 and '/reserve' in ledger.calls[0][1]


def test_retry_reserves_again_and_unique_id_each_attempt(monkeypatch):
    import tr_news
    monkeypatch.setattr(tr_news, '_sleep', lambda _: None)
    _, metered, ledger, raw = setup()
    raw.routes['scrapecreators'] = [Resp(503), Resp(payload={'results': []})]
    tr_news._scrapecreators(metered, 'ship fire', NOW, {'scrapecreators': 'test'})
    reserves = [json.loads(c[2]['data']) for c in ledger.calls if '/reserve' in c[1]]
    assert len(reserves) == 2 and reserves[0]['id'] != reserves[1]['id']


def test_claude_models_limits_usage_and_no_hidden_retry():
    from tr_budget import ClaudeClient
    _, metered, ledger, raw = setup()
    claude = ClaudeClient(metered, 'test')
    assert claude.generate_json('group these', task='grouping') == {'ok': True}
    payload = [c[2]['json'] for c in raw.calls if c[1].endswith('/messages')][0]
    assert payload['model'] == 'claude-haiku-5-5' and payload['max_tokens'] == 4000
    assert payload['thinking'] == {'type': 'disabled'}
    claude.generate_json('write', task='writing')
    assert raw.calls[-1][2]['json']['model'] == 'claude-sonnet-5-5'
    assert raw.calls[-1][2]['json']['max_tokens'] == 4000
    # Sonnet 5.5 rejects "disabled"; "between_tools" turns thinking off and takes no other field.
    assert raw.calls[-1][2]['json']['thinking'] == {'type': 'between_tools'}
    for call in raw.calls:
        body = call[2]['json']
        assert not {'temperature', 'top_p', 'top_k', 'output_config'} & set(body)
        if call[1].endswith('/count_tokens'):
            assert 'thinking' not in body and 'max_tokens' not in body
    assert len([c for c in ledger.calls if '/settle' in c[1]]) == 2


def test_default_list_rate_reserves_and_settles_1880_micros():
    from tr_budget import MeteredSession, SCRAPECREATORS_DEFAULT_CREDIT_MICROS
    assert SCRAPECREATORS_DEFAULT_CREDIT_MICROS == 1880
    budget, _, ledger, raw = setup()
    metered = MeteredSession(raw, budget)
    metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert json.loads(ledger.calls[0][2]['data'])['micros'] == 1880
    assert json.loads(ledger.calls[1][2]['data'])['actualMicros'] == 1880
    assert len(raw.calls) == 1


@pytest.mark.parametrize('rate', [0, -1, 'invalid', True])
def test_invalid_explicit_account_rate_fails_closed(rate):
    from tr_budget import MeteredSession, BudgetError
    budget, _, ledger, raw = setup()
    metered = MeteredSession(raw, budget, scrape_credit_micros=rate)
    with pytest.raises(BudgetError):
        metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert not raw.calls and not ledger.calls


def test_monthly_worst_case_includes_retries_and_all_claude_tasks_under_149():
    from tr_budget import monthly_worst_case
    costs = monthly_worst_case(scrape_credit_micros=1880)
    assert costs['total_micros'] < 149_000_000
    assert costs['days'] == 31 and costs['search_attempts'] == 3
    assert costs['writing_micros'] == 65_868_800  # includes 10% input margin
    assert costs['targeted_micros'] == 9_091_680  # 31 * 52 runs * 1 * 3 * .001880
    assert costs['sweeps'] == 125  # 31 days of six-hour slots, one of them up to 30 minutes early
    assert costs['agreement_micros'] == 5_766_000  # 31 × 60 × (11000 × .1 + 4000 × .5)
    assert costs['draft_micros'] == 9_300_000  # 31 × 40 × (55000 × .1 + 4000 × .5)
    assert costs['total_micros'] == 145_919_330


def test_unpriced_endpoint_and_provider_override_fail_before_spending():
    from tr_budget import BudgetError
    _, metered, ledger, raw = setup()
    with pytest.raises(BudgetError):
        metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/expensive/unknown')
    with pytest.raises(BudgetError):
        metered.paid_request('gemini', 'POST', 'https://generativelanguage.googleapis.com/v1beta/models/expensive:generateContent',
                             json={'generationConfig': {'maxOutputTokens': 512}})
    assert not ledger.calls and not raw.calls


def test_prompt_token_bound_and_daily_limit_prevent_paid_call():
    from tr_budget import ClaudeClient, ClaudeError
    _, metered, ledger, raw = setup()
    claude = ClaudeClient(metered, 'test')
    raw.routes['count_tokens'] = Resp(payload={'input_tokens': 12001})
    with pytest.raises(ClaudeError, match='token bound'):
        claude.generate_json('write', task='writing')
    assert not ledger.calls
    raw.routes['count_tokens'] = Resp(payload={'input_tokens': 100})
    claude.generate_json('topics', task='expansion')
    calls = len(raw.calls)
    with pytest.raises(ClaudeError, match='daily'):
        claude.generate_json('topics', task='expansion')
    assert len(raw.calls) == calls


class WritingPrompt(str):
    def compact(self):
        self.compactions = getattr(self, 'compactions', 0) + 1
        return 'short'


@pytest.mark.parametrize('first,expected', [(12000, ['full']), (12001, ['full', 'short'])])
def test_writer_counts_exact_payload_and_only_pays_for_admitted_version(first, expected):
    from tr_budget import ClaudeClient
    _, metered, ledger, raw = setup()
    client = ClaudeClient(metered, 'test')
    raw.routes['count_tokens'] = [Resp(payload={'input_tokens': first}), Resp(payload={'input_tokens': 100})]
    prompt = WritingPrompt('full')
    assert client.generate_json(prompt) == {'ok': True}
    counted = [kw['json'] for _, url, kw in raw.calls if url.endswith('/count_tokens')]
    paid = [kw['json'] for _, url, kw in raw.calls if url.endswith('/messages')]
    assert [c['messages'][0]['content'] for c in counted] == expected
    assert getattr(prompt, 'compactions', 0) == len(expected) - 1
    assert len(paid) == 1 and paid[0]['messages'] == counted[-1]['messages']
    assert 'JSON' in paid[0]['system'] and all(c['system'] == paid[0]['system'] for c in counted)
    assert json.loads(ledger.calls[0][2]['data'])['micros'] == (66400 if first == 12000 else 40220)
    assert client.calls == {'2026-12-05:writing': 1}


@pytest.mark.parametrize('second,reason', [(Resp(payload={'input_tokens': 12001}), 'token bound'),
                                            (Resp(503), 'token-count-unavailable')])
def test_rejected_writer_fallback_never_spends_or_consumes_quota(second, reason):
    from tr_budget import ClaudeClient, ClaudeError
    _, metered, ledger, raw = setup()
    client = ClaudeClient(metered, 'test')
    raw.routes['count_tokens'] = [Resp(payload={'input_tokens': 18000}), second]
    prompt = WritingPrompt('full')
    with pytest.raises(ClaudeError, match=reason):
        client.generate_json(prompt)
    assert len(raw.calls) == 2 and all(url.endswith('/count_tokens') for _, url, _ in raw.calls)
    assert prompt.compactions == 1 and not ledger.calls and not client.calls


def test_paid_redirect_is_not_followed_and_reservation_stays_spent():
    _, metered, ledger, raw = setup()
    raw.routes['scrapecreators'] = Resp(302, headers={'location': 'https://other.test'})
    response = metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert response.status_code == 302
    assert raw.calls[0][2]['allow_redirects'] is False
    assert len(ledger.calls) == 1


def test_claude_budget_failure_propagates_for_daily_cap_alert():
    from tr_budget import ClaudeClient, BudgetError
    _, metered, _, raw = setup({'/reserve': Resp(409, payload={'ok': False})})
    with pytest.raises(BudgetError):
        ClaudeClient(metered, 'test').generate_json('group', task='grouping')
    assert all('/count_tokens' in c[1] for c in raw.calls)


def test_count_failure_makes_no_paid_call():
    from tr_budget import ClaudeClient, ClaudeError
    _, metered, ledger, raw = setup()
    raw.routes['count_tokens'] = Resp(503)
    # An Anthropic count failure skips that step (ClaudeError); it is not a ledger failure.
    with pytest.raises(ClaudeError, match='token-count-unavailable'):
        ClaudeClient(metered, 'test').generate_json('group', task='grouping')
    assert not ledger.calls


def test_scrapecreators_cached_zero_credit_response_refunds_reservation():
    _, metered, ledger, raw = setup()
    raw.routes['scrapecreators'] = Resp(payload={'credits_charged': 0, 'results': []})
    metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert json.loads(ledger.calls[-1][2]['data'])['actualMicros'] == 0


@pytest.mark.parametrize('oversized', [False, True])
def test_real_grouping_and_writer_paths_use_task_models_and_token_limits(oversized):
    from tr_budget import ClaudeClient
    from tr_events import group_events
    from tr_writer import write
    from tr_news import Lead
    from tr_links import LinkResult
    _, metered, ledger, raw = setup()
    client = ClaudeClient(metered, 'test')
    draft = {'title': 'Tanker fire', 'summary': 'A tanker caught fire.', 'paragraphs': ['Publisher reports a fire.'],
             'event_date': '2026-12-05', 'subjects': [], 'social': {'x': '', 'instagram': '', 'forum': ''}, 'follow_up_of': None}
    raw.routes['anthropic'] = [
        Resp(payload={'content': [{'type': 'text', 'text': '{"events": []}'}], 'usage': {'input_tokens': 100, 'output_tokens': 10}}),
        Resp(payload={'content': [{'type': 'text', 'text': json.dumps(draft)}], 'usage': {'input_tokens': 100, 'output_tokens': 100}}),
    ]
    assert group_events([Lead('https://a.test/news', 'Tanker fire', 'A', '2026-12-05', 'feed', '')], [],
                        generate=client.generate_json, now=NOW) == []
    sources = [LinkResult(f'https://source{i}.test/news', f'https://source{i}.test/news', 200, True, '', 'x' * 7000, '2026-12-05')
               for i in range(7)]
    if oversized:
        raw.routes['count_tokens'] = [Resp(payload={'input_tokens': 15000}), Resp(payload={'input_tokens': 4500})]
    assert write({'event_date': '2026-12-05'}, sources, [], generate=client.generate_json)['title'] == 'Tanker fire'
    paid = [c for c in raw.calls if c[1].endswith('/messages')]
    assert [(c[2]['json']['model'], c[2]['json']['max_tokens']) for c in paid] == [
        ('claude-haiku-5-5', 4000), ('claude-sonnet-5-5', 4000)]
    prompt = paid[1][2]['json']['messages'][0]['content']
    assert 'source5.test' in prompt and 'source6.test' not in prompt
    assert 'x' * 6001 not in prompt
    if oversized:
        full = raw.calls[-3][2]['json']['messages'][0]['content']
        assert len(prompt) < len(full) and all(f'source{i}.test' in prompt for i in range(6))
    assert len([c for c in ledger.calls if '/reserve' in c[1]]) == 2


def test_reservations_follow_utc_month_rollover_and_settle_original_id():
    from tr_budget import Budget
    _, _, ledger, _ = setup()
    current = [datetime(2026, 12, 31, 23, 59, 50, tzinfo=timezone.utc)]
    budget = Budget(SiteClient(ledger, 'https://site.test', 'test'), NOW, clock=lambda: current[0])
    first = budget.reserve(3000, reservation_id='december')
    current[0] = datetime(2027, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
    budget.reserve(3000, reservation_id='january')
    budget.settle(first, 1000)
    budget.spent()
    payloads = [json.loads(c[2]['data']) for c in ledger.calls if c[0] == 'POST']
    assert [payloads[i]['month'] for i in (0, 1)] == ['2026-12', '2027-01']
    assert payloads[2] == {'id': 'december', 'actualMicros': 1000}
    assert ledger.calls[-1][1].endswith('?month=2027-01')


def test_claude_daily_counter_uses_current_utc_day_after_midnight():
    from tr_budget import Budget, ClaudeClient
    _, metered, ledger, raw = setup()
    current = [datetime(2026, 12, 31, 23, 59, 50, tzinfo=timezone.utc)]
    metered.budget = Budget(SiteClient(ledger, 'https://site.test', 'test'), NOW, clock=lambda: current[0])
    client = ClaudeClient(metered, 'test')
    client.generate_json('topics', task='expansion')
    current[0] = datetime(2027, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
    client.generate_json('topics', task='expansion')
    assert client.calls == {'2026-12-31:expansion': 1, '2027-01-01:expansion': 1}
    assert len([c for c in raw.calls if c[1].endswith('/messages')]) == 2


@pytest.mark.parametrize('fixed', [False, True])
def test_main_uses_live_budget_clock_unless_now_injected(monkeypatch, tmp_path, fixed):
    import trends_main
    current = [datetime(2026, 12, 31, 23, 59, 50, tzinfo=timezone.utc)]
    class Clock:
        @staticmethod
        def now(tz): return current[0]
    monkeypatch.setattr(trends_main, 'datetime', Clock)
    samples = []
    def run(args, env, session, generate, now, report, max_stories, budget_clock=None):
        samples.append(budget_clock())
        current[0] = datetime(2027, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
        samples.append(budget_clock())
    monkeypatch.setattr(trends_main, '_run', run)
    assert trends_main.main(['--out', str(tmp_path)], environ={}, now=NOW if fixed else None) == 0
    assert samples == ([NOW, NOW] if fixed else [datetime(2026, 12, 31, 23, 59, 50, tzinfo=timezone.utc), current[0]])


def test_actual_above_reservation_is_recorded_once():
    budget, _, ledger, _ = setup()
    reservation = budget.reserve(1000, reservation_id='underestimate')
    budget.settle(reservation, 1250)
    budget.settle(reservation, 1250)
    assert [json.loads(c[2]['data']) for c in ledger.calls if '/settle' in c[1]] == [
        {'id': 'underestimate', 'actualMicros': 1250}]


def test_claude_input_estimate_has_ten_percent_margin_and_actual_overrun_is_settled():
    from tr_budget import ClaudeClient
    _, metered, ledger, raw = setup()
    raw.routes['count_tokens'] = Resp(payload={'input_tokens': 101})
    raw.routes['anthropic'] = Resp(payload={'content': [{'type': 'text', 'text': '{"ok": true}'}],
                                          'usage': {'input_tokens': 20000, 'output_tokens': 2500}})
    assert ClaudeClient(metered, 'fixture').generate_json('write', task='writing') == {'ok': True}
    assert json.loads(ledger.calls[0][2]['data'])['micros'] == 40224  # ceil(101 * 1.1) * 2 + 4000 * 10
    assert json.loads(ledger.calls[1][2]['data'])['actualMicros'] == 65000


def test_monthly_bound_includes_input_safety_margin():
    from tr_budget import monthly_worst_case
    costs = monthly_worst_case(1880)
    assert costs['writing_micros'] == 65_868_800  # 31 * 32 * (13200 * 2 + 4000 * 10)
    assert costs['grouping_micros'] == 11_160_000  # 31 * 48 * (55000 * .1 + 4000 * .5)


@pytest.mark.parametrize('queries', [[], ['one'], ['one', 'two', 'three', 'four']])
def test_flash_lite_search_reserves_bounded_prompt_and_settles_one_fee(queries):
    import tr_news
    _, metered, ledger, raw = setup()
    raw.routes['generativelanguage'] = Resp(payload={
        'candidates': [{'content': {'parts': [{'text': 'NONE'}]},
                        'groundingMetadata': {'webSearchQueries': queries}}],
        'usageMetadata': {'promptTokenCount': 100, 'candidatesTokenCount': 50, 'thoughtsTokenCount': 10}})
    assert tr_news._gemini(metered, 'ship fire', NOW, {'gemini': 'fixture'}) == []
    assert raw.calls[0][1].endswith('/models/gemini-2.5-flash-lite:generateContent')
    config = raw.calls[0][2]['json']['generationConfig']
    assert config == {'maxOutputTokens': 512, 'thinkingConfig': {'thinkingBudget': 0}}
    assert json.loads(ledger.calls[0][2]['data'])['micros'] == 35318  # $0.035 + ceil(1127*.10 + 512*.40)
    assert json.loads(ledger.calls[1][2]['data'])['actualMicros'] == 35034  # One prompt + 100*.1 + 60*.4


def test_deprecated_gemini_alias_is_refused_before_reservation():
    from tr_budget import BudgetError
    _, metered, ledger, raw = setup()
    with pytest.raises(BudgetError, match='unpriced Gemini model'):
        metered.paid_request('gemini', 'POST',
                             'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent',
                             json={'generationConfig': {'maxOutputTokens': 512}})
    assert not ledger.calls and not raw.calls


def test_flash_lite_missing_usage_retains_full_reservation():
    import tr_news
    _, metered, ledger, raw = setup()
    raw.routes['generativelanguage'] = Resp(payload={'candidates': [{'content': {'parts': [{'text': 'NONE'}]}}]})
    tr_news._gemini(metered, 'ship fire', NOW, {'gemini': 'fixture'})
    assert json.loads(ledger.calls[0][2]['data'])['micros'] == 35318
    assert json.loads(ledger.calls[1][2]['data'])['actualMicros'] == 35318


@pytest.mark.parametrize('content,stop,reason', [
    ('', 'end_turn', 'empty-response'),
    ('  ', 'end_turn', 'empty-response'),
    ('not JSON', 'end_turn', 'invalid-json'),
    ('[]', 'end_turn', 'invalid-json'),
    ('```', 'end_turn', 'empty-response'),
    ('{"partial":', 'max_tokens', 'incomplete-response:max_tokens'),
    ('{"valid":true}', 'max_tokens', 'incomplete-response:max_tokens'),
    ('{"valid":true}', 'refusal', 'refusal'),
    ('{"valid":true}', 'pause_turn', 'incomplete-response:pause_turn'),
])
def test_unusable_claude_output_has_skippable_reason_and_still_settles(content, stop, reason):
    from tr_budget import ClaudeClient, ClaudeError
    _, metered, ledger, raw = setup()
    raw.routes['anthropic'] = Resp(payload={'content': [{'type': 'text', 'text': content}],
        'stop_reason': stop, 'usage': {'input_tokens': 100, 'output_tokens': 10}})
    with pytest.raises(ClaudeError) as error:
        ClaudeClient(metered, 'fixture').generate_json('write', task='writing')
    assert error.value.reason == reason
    assert len([call for call in ledger.calls if '/reserve' in call[1]]) == 1
    assert len([call for call in ledger.calls if '/settle' in call[1]]) == 1


@pytest.mark.parametrize('status', [401, 402, 403])
def test_uncharged_scrapecreators_refusal_releases_reservation_and_stops_later_calls(status):
    import tr_news
    from tr_report import Report
    _, metered, ledger, raw = setup()
    raw.routes['scrapecreators'] = Resp(status)
    found, failed = tr_news.find_news(metered, ['ship fire', 'port closed', 'tanker seized'], NOW,
                                      {'scrapecreators': 'fixture'},
                                      providers=[('scrapecreators', tr_news._scrapecreators)])
    assert found == [] and failed == ['scrapecreators']
    # One request is sent and refused; its reservation settles to zero, and no later call is sent.
    assert len([c for c in raw.calls if 'scrapecreators' in c[1]]) == 1
    settles = [json.loads(c[2]['data']) for c in ledger.calls if '/settle' in c[1]]
    assert [s['actualMicros'] for s in settles] == [0]
    assert metered.refused == {'scrapecreators': status}
    report = Report(dry=False, providers_failed=['scrapecreators', 'reddit', 'scrapecreators'])
    assert report.render().count('scrapecreators') == 1


def test_other_scrapecreators_failures_keep_the_full_reservation():
    _, metered, ledger, raw = setup()
    raw.routes['scrapecreators'] = Resp(429)
    metered.paid_request('scrapecreators', 'GET', 'https://api.scrapecreators.com/v1/google/search')
    assert not [c for c in ledger.calls if '/settle' in c[1]]
    assert metered.refused == {}


def test_refusal_is_checked_before_content_and_names_its_category():
    from tr_budget import ClaudeClient, ClaudeError
    _, metered, ledger, raw = setup()
    raw.routes['anthropic'] = Resp(payload={'content': [], 'stop_reason': 'refusal',
                                            'stop_details': {'type': 'refusal', 'category': 'cyber'},
                                            'usage': {'input_tokens': 100, 'output_tokens': 0}})
    with pytest.raises(ClaudeError) as error:
        ClaudeClient(metered, 'fixture').generate_json('agree', task='agreement')
    assert error.value.reason == 'refusal:cyber'
    assert len([call for call in ledger.calls if '/settle' in call[1]]) == 1


def test_settlement_refused_by_the_server_cap_fails_closed():
    from tr_budget import BudgetError
    budget, _, ledger, _ = setup({'/reserve': Resp(payload={'ok': True}), '/settle': Resp(409, payload={'ok': False})})
    reservation = budget.reserve(1000)
    with pytest.raises(BudgetError, match='cap'):
        budget.settle(reservation, 5000)
    assert reservation.settled is False
