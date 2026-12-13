from datetime import datetime, timezone

import requests

import tr_links
import tr_news
from tr_testkit import Fake, Resp

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
KEYS = {"gemini": "G-SECRET", "openai": "O-SECRET", "scrapecreators": "S-SECRET"}


def gemini(text="2026-12-03 Tanker seized off Oman - Reuters", chunks=None):
    chunks = chunks if chunks is not None else [
        {"web": {"uri": "https://www.reuters.com/world/tanker-seized-1", "title": "reuters.com"}}]
    return Resp(payload={"candidates": [{
        "content": {"parts": [{"text": text}]},
        "groundingMetadata": {
            "groundingChunks": chunks,
            "groundingSupports": [{"segment": {"text": "Tanker seized off Oman"},
                                   "groundingChunkIndices": [0]}]}}]})


def openai(url="https://gcaptain.com/ship-fire-at-port/", date="2026-12-04"):
    text = f"{date} Fire on container ship at port. gCaptain"
    return Resp(payload={"output": [{"type": "message", "content": [{
        "type": "output_text", "text": text,
        "annotations": [{"type": "url_citation", "url": url, "title": "Ship fire at port",
                         "start_index": 5, "end_index": 20}]}]}]})


def sc(results):
    return Resp(payload={"results": results})


def routes(g=None, o=None, s=None):
    return {"generativelanguage": g or gemini(), "api.openai.com": o or openai(),
            "scrapecreators": s or sc([{"url": "https://www.tradewindsnews.com/x/ship-collision",
                                        "title": "Ship collision in strait", "date": "2026-12-04T05:00:00Z"}])}


def no_sleep(monkeypatch):
    monkeypatch.setattr(tr_news, "_sleep", lambda s: None)
    monkeypatch.setattr(tr_links, "_sleep", lambda s: None)


def test_each_provider_response_parses_into_leads(monkeypatch):
    no_sleep(monkeypatch)
    leads, failed = tr_news.find_news(Fake(routes()), ["ship seized"], NOW, KEYS)
    assert failed == []
    by = {l.provider: l for l in leads}
    assert by["gemini"].url == "https://www.reuters.com/world/tanker-seized-1"
    assert by["gemini"].date == "2026-12-03" and by["gemini"].outlet == "reuters.com"
    assert "openai" not in by
    assert by["scrapecreators"].date == "2026-12-04"
    assert by["scrapecreators"].outlet == "tradewindsnews.com"


def test_provider_503_is_reported_and_others_still_return(monkeypatch):
    no_sleep(monkeypatch)
    f = Fake(routes(g=Resp(503)))
    leads, failed = tr_news.find_news(f, ["ship seized"], NOW, KEYS)
    assert failed == ["gemini"]
    assert {l.provider for l in leads} == {"scrapecreators"}
    assert sum(1 for c in f.calls if "generativelanguage" in c[1]) == 3  # 1 try + 2 retries


def test_credit_refusal_logs_only_known_reasons(capsys):
    for body, expected in [
        ({'error': 'api_key_credit_limit_exceeded', 'message': 'SECRET'}, 'key credit limit'),
        ({'message': "Looks like you're out of credits :( SECRET"}, 'team out of credits'),
        ({'message': 'SECRET'}, 'HTTP 402'),
    ]:
        raw = Fake(routes(s=Resp(402, payload=body)))
        leads, failed = tr_news.find_news(raw, ['SECRET headline'], NOW, KEYS)
        assert leads and failed == ['scrapecreators']
        log = capsys.readouterr().out
        assert expected in log and 'HTTP 402' in log and 'SECRET' not in log


def test_refused_sweep_does_not_consume_unsent_targeted_query():
    desk = SearchDesk()
    raw = Fake(routes())
    raw.refused = {'scrapecreators': 402}
    assert tr_news.targeted_search(raw, ['ship fire'], NOW, KEYS, desk) == ([], ['scrapecreators'])
    assert not raw.calls and not desk.list('lastrun')
    raw.refused.clear()
    leads, failed = tr_news.targeted_search(raw, [], NOW, KEYS, desk)
    assert leads and not failed and len(raw.calls) == 1


def test_targeted_credit_refusal_retains_tip_until_success_or_expiry():
    desk = SearchDesk()
    raw = Fake(routes(s=Resp(402)))
    assert tr_news.targeted_search(raw, ['ship fire'], NOW, KEYS, desk) == ([], ['scrapecreators'])
    leads, errors = tr_news.targeted_search(Fake(routes()), [], NOW, KEYS, desk)
    assert leads and not errors and not desk.list('search_queue')


def test_missing_results_not_cached_as_empty_search():
    desk = SearchDesk()
    raw = Fake(routes(s=Resp(payload={'success': False})))
    assert tr_news.targeted_search(raw, ['ship fire'], NOW, KEYS, desk) == ([], ['scrapecreators'])
    assert not desk.list('cache')


def test_network_error_is_reported(monkeypatch):
    no_sleep(monkeypatch)
    f = Fake(routes(s=requests.Timeout("boom")))
    leads, failed = tr_news.find_news(f, ["a"], NOW, KEYS)
    assert failed == ["scrapecreators"] and leads


def test_missing_key_skips_provider_and_is_listed(monkeypatch):
    no_sleep(monkeypatch)
    f = Fake(routes())
    leads, failed = tr_news.find_news(f, ["a"], NOW, {"gemini": "k"})
    assert failed == ["scrapecreators: no key"]
    assert {l.provider for l in leads} == {"gemini"}
    assert not any("openai" in c[1] or "scrapecreators" in c[1] for c in f.calls)


def test_api_key_never_appears_in_a_url_or_output(monkeypatch, capsys):
    no_sleep(monkeypatch)
    f = Fake(routes(g=Resp(500)))
    tr_news.find_news(f, ["a"], NOW, KEYS)
    assert all("G-SECRET" not in c[1] for c in f.calls)
    out = capsys.readouterr()
    assert "SECRET" not in out.out + out.err


def test_a_failing_provider_is_dropped_after_two_failed_topics(monkeypatch):
    no_sleep(monkeypatch)
    f = Fake(routes(g=Resp(500)))
    tr_news.find_news(f, ["a", "b", "c", "d"], NOW, KEYS)
    assert sum(1 for c in f.calls if "generativelanguage" in c[1]) == 6  # 2 topics x 3 tries


def test_leads_dedupe_by_final_url(monkeypatch):
    no_sleep(monkeypatch)
    wrapped = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
    r = routes(
        g=gemini(chunks=[{"web": {"uri": wrapped, "title": "gcaptain.com"}}]),
        o=openai(url="https://gcaptain.com/ship-fire-at-port/?utm_source=x"),
        s=sc([]))
    r[wrapped] = Resp(302, headers={"location": "https://gcaptain.com/ship-fire-at-port"})
    # The wrapper route must match before the Gemini API route: it is the redirect target.
    f = Fake({wrapped: r.pop(wrapped), **r})
    leads, _ = tr_news.find_news(f, ["a"], NOW, KEYS)
    assert [l.url for l in leads] == ["https://gcaptain.com/ship-fire-at-port"]


def test_a_lead_dated_three_days_ago_is_dropped(monkeypatch):
    no_sleep(monkeypatch)
    f = Fake(routes(g=gemini(text="2026-12-01 Tanker seized off Oman"), o=openai(date="2026-12-02"),
                    s=sc([{"url": "https://a.com/b/c", "title": "Old seizure", "date": "2026-11-30"},
                          {"url": "https://a.com/b/d", "title": "Undated vessel seizure"},
                          {"url": "https://gcaptain.com/ship-fire-at-port/", "title": "Fire", "date": "2026-12-02"}])))
    leads, _ = tr_news.find_news(f, ["a"], NOW, KEYS)
    assert {l.url for l in leads} == {"https://gcaptain.com/ship-fire-at-port/", "https://a.com/b/d"}
    # 2026-12-02 is exactly 48h before NOW's day: kept; 12-01 and 11-30 dropped; undated kept.
    assert all(l.date is None or l.date >= "2026-12-02" for l in leads)


def test_routine_only_leads_dropped_unless_newsworthy(monkeypatch):
    no_sleep(monkeypatch)
    f = Fake(routes(g=gemini(chunks=[]), o=openai(url="https://x.com/a/b"), s=sc([
        {"url": "https://a.com/1/1", "title": "MV Star departed Fujairah, ETA Dubai", "date": "2026-12-04"},
        {"url": "https://a.com/2/2", "title": "MV Star departed after fire on board", "date": "2026-12-04"},
        {"url": "https://a.com/3/3", "title": "Port reopens", "date": "2026-12-04"}])))
    leads, _ = tr_news.find_news(f, ["a"], NOW, KEYS)
    urls = {l.url for l in leads if l.provider == "scrapecreators"}
    assert urls == {"https://a.com/2/2", "https://a.com/3/3"}


def test_none_answer_gives_no_leads(monkeypatch):
    no_sleep(monkeypatch)
    leads, failed = tr_news.find_news(Fake(routes(g=gemini(text="NONE"), o=Resp(payload={"output": []}),
                                                  s=sc([]))), ["a"], NOW, KEYS)
    assert leads == [] and failed == []


def test_wrapper_lead_outlet_is_the_chunk_domain_not_the_wrapper(monkeypatch):
    no_sleep(monkeypatch)
    wrapped = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
    f = Fake({wrapped: Resp(302, headers={"location": "https://www.reuters.com/world/tanker-seized-1"}),
              "generativelanguage": gemini(chunks=[{"web": {"uri": wrapped, "title": "reuters.com"}}])})
    leads, _ = tr_news.find_news(f, ["a"], NOW, {"gemini": "k"})
    assert leads[0].outlet == "reuters.com" and leads[0].url.startswith("https://www.reuters.com/")


def test_wrapper_outlet_recomputed_when_title_is_not_a_domain(monkeypatch):
    no_sleep(monkeypatch)
    wrapped = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
    f = Fake({wrapped: Resp(302, headers={"location": "https://www.gcaptain.com/x/y"}),
              "generativelanguage": gemini(chunks=[{"web": {"uri": wrapped, "title": "Some Headline"}}])})
    leads, _ = tr_news.find_news(f, ["a"], NOW, {"gemini": "k"})
    assert leads[0].outlet == "gcaptain.com"


def test_good_copy_survives_a_stale_duplicate_of_the_same_url(monkeypatch):
    no_sleep(monkeypatch)
    url = "https://a.com/b/c"
    f = Fake(routes(g=gemini(chunks=[]), o=Resp(payload={"output": []}), s=sc([
        {"url": url, "title": "Tanker seizure", "date": "2026-12-04"},
        {"url": url, "title": "Tanker seizure", "date": "2026-11-20"}])))
    leads, _ = tr_news.find_news(f, ["a"], NOW, KEYS)
    assert [l.date for l in leads] == ["2026-12-04"]


def test_undated_first_copy_does_not_hide_dated_old_duplicate(monkeypatch):
    no_sleep(monkeypatch)
    url = "https://a.com/b/c"
    f = Fake(routes(g=gemini(chunks=[]), o=Resp(payload={"output": []}), s=sc([
        {"url": url, "title": "Tanker seizure"},
        {"url": url, "title": "Tanker seizure", "date": "2026-11-20"}])))
    leads, _ = tr_news.find_news(f, ["a"], NOW, KEYS)
    assert leads == []


def test_routine_copy_merged_with_newsworthy_copy_is_kept(monkeypatch):
    no_sleep(monkeypatch)
    url = "https://a.com/b/c"
    f = Fake(routes(g=gemini(chunks=[]), o=Resp(payload={"output": []}), s=sc([
        {"url": url, "title": "MV Star departed, ETA Dubai", "date": "2026-12-04"},
        {"url": url, "title": "MV Star fire", "date": "2026-12-04"}])))
    leads, _ = tr_news.find_news(f, ["a"], NOW, KEYS)
    assert len(leads) == 1


def test_wrappers_not_resolved_for_filtered_leads(monkeypatch):
    no_sleep(monkeypatch)
    wrapped = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
    f = Fake({wrapped: Resp(302, headers={"location": "https://x.com/a/b"}),
              "generativelanguage": gemini(text="2026-11-01 Tanker seized off Oman", chunks=[{"web": {"uri": wrapped, "title": "x.com"}}])})
    leads, _ = tr_news.find_news(f, ["a"], NOW, {"gemini": "k"})
    assert leads == [] and not any(wrapped in c[1] for c in f.calls)


def test_unexpected_200_shapes_are_provider_failures(monkeypatch):
    no_sleep(monkeypatch)
    null = Resp()
    null._p = None
    for g in (null, Resp(payload=[]), Resp(payload={"candidates": [None]})):
        leads, failed = tr_news.find_news(Fake(routes(g=g)), ["a"], NOW, KEYS)
        assert failed == ["gemini"] and leads


def test_strip_tracking_drops_only_tracking_params_and_the_fragment():
    assert tr_news.strip_tracking(
        "https://www.jpost.com/middle-east/article-916370?utm_source=openai") == \
        "https://www.jpost.com/middle-east/article-916370"
    assert tr_news.strip_tracking("https://a.com/News/1/?id=7&utm_medium=x&fbclid=y#top") == "https://a.com/News/1/?id=7"
    assert tr_news.strip_tracking("https://a.com/News/1/") == "https://a.com/News/1/"  # case and slash kept


def test_lead_urls_lose_tracking_params(monkeypatch):
    no_sleep(monkeypatch)
    f = Fake(routes(s=sc([{"url": "https://gcaptain.com/ship-fire-at-port/?utm_source=search", "title": "Ship fire", "date": "2026-12-04"}])))
    leads, _ = tr_news.find_news(f, ["a"], NOW, KEYS)
    assert "https://gcaptain.com/ship-fire-at-port/" in [l.url for l in leads]
    assert not any("utm_" in l.url for l in leads)


def test_targeted_search_cache_and_cap(monkeypatch):
    no_sleep(monkeypatch)
    from tr_news import targeted_search
    class Desk:
        def __init__(self): self.values = {}; self.expires = []
        def list(self, ns): return [{"key":key,"value":value,"expiresAt":None} for (namespace,key),value in self.values.items() if namespace == ns]
        def delete(self, ns, key): self.values.pop((ns,key),None)
        def get(self, ns, key, default=None): return self.values.get((ns, key), default)
        def put(self, ns, key, value, expires_at=None):
            self.values[(ns, key)] = value
            if ns == "cache":
                self.expires.append(expires_at)
    desk = Desk()
    raw = Fake(routes())
    leads, failed = targeted_search(raw, ['tanker fire', 'port closure'], NOW, KEYS, desk, active=True)
    assert leads and not failed
    assert len(raw.calls) == 1 and '/google/search' in raw.calls[0][1]
    assert desk.expires == ['2026-12-04T12:30:00Z']
    again, _ = targeted_search(raw, ['tanker fire'], NOW, KEYS, desk, active=True)
    assert len(raw.calls) == 2 and leads[0] in again
    assert raw.calls[-1][2]["params"]["query"] == "port closure news"


def test_sweep_uses_rotation_and_never_openai(monkeypatch):
    no_sleep(monkeypatch)
    from tr_news import sweep_topics
    topics = [f'topic {i}' for i in range(15)]
    assert len(sweep_topics(topics, NOW)) == 3
    assert set(sweep_topics(topics, NOW)).isdisjoint(sweep_topics(topics, NOW.replace(hour=18)))
    raw = Fake(routes())
    tr_news.find_news(raw, ['seizure'], NOW, KEYS)
    assert not any('api.openai.com' in c[1] for c in raw.calls)
    config = raw.calls[0][2]['json']['generationConfig']
    assert config['maxOutputTokens'] == 512 and config['thinkingConfig']['thinkingBudget'] == 0


def test_search_leads_keep_first_seen_to_seconds(monkeypatch):
    no_sleep(monkeypatch)
    leads, _ = tr_news.find_news(Fake(routes()), ['ship seized'], NOW, KEYS)
    assert leads[0].first_seen == '2026-12-04T12:00:00Z'


class SearchDesk:
    def __init__(self):
        self.values = {}
        self.expiries = {}
        self.now = NOW
    def list(self, ns):
        return [{"key":key,"value":value,"expiresAt":self.expiries.get((namespace,key))}
                for (namespace,key),value in self.values.items() if namespace == ns
                and (not self.expiries.get((namespace,key)) or datetime.fromisoformat(self.expiries[namespace,key].replace("Z","+00:00")) > self.now)]
    def delete(self, ns, key):
        self.values.pop((ns,key),None)
    def get(self, ns, key, default=None):
        return self.values.get((ns, key), default)
    def put(self, ns, key, value, expires_at=None):
        self.values[ns,key] = value
        self.expiries[ns,key] = expires_at
    def expire_cache(self):
        self.values = {key:value for key,value in self.values.items() if key[0] != 'cache'}


def test_targeted_search_rotates_unseen_then_oldest_even_after_failures(monkeypatch):
    from datetime import timedelta
    no_sleep(monkeypatch)
    desk = SearchDesk()
    raw = Fake(routes(s=Resp(503)))
    queries = ['first ship fire', 'second ship fire', 'third ship fire']
    searched = []
    for run in range(4):
        start = len(raw.calls)
        tr_news.targeted_search(raw, queries, NOW + timedelta(minutes=15*run), KEYS, desk, active=True)
        attempted = {call[2]['params']['query'] for call in raw.calls[start:]}
        assert len(attempted) == 1
        searched.append(attempted.pop())
    assert searched == ['first ship fire news', 'second ship fire news', 'third ship fire news', 'first ship fire news']


def test_targeted_search_cache_does_not_hide_unsearched_queries_or_later_cached_results(monkeypatch):
    from datetime import timedelta
    no_sleep(monkeypatch)
    desk = SearchDesk()
    raw = Fake(routes())
    first, _ = tr_news.targeted_search(raw, ['first ship fire'], NOW, KEYS, desk, active=True)
    # Cached first ship fire is behind more uncached work than the call cap.
    found, _ = tr_news.targeted_search(raw, ['second ship fire','third ship fire','first ship fire'], NOW+timedelta(minutes=15), KEYS, desk, active=True)
    assert len(raw.calls) == 2
    assert first[0] in found
    assert [call[2]['params']['query'] for call in raw.calls] == ['first ship fire news','second ship fire news']
    desk.expire_cache()
    tr_news.targeted_search(raw, ['first ship fire','second ship fire','third ship fire'], NOW+timedelta(minutes=45), KEYS, desk, active=True)
    assert raw.calls[-1][2]['params']['query'] == 'third ship fire news'


def test_unattempted_social_queries_survive_runs_without_another_social_sweep(monkeypatch):
    from datetime import timedelta
    no_sleep(monkeypatch)
    desk, raw = SearchDesk(), Fake(routes())
    tr_news.targeted_search(raw, ['tanker fire in Dover','tanker fire in Genoa','tanker fire in Malta'], NOW, KEYS, desk, active=True)
    queued = desk.list('search_queue')
    assert {entry['value']['query'] for entry in queued} == {'tanker fire in Genoa','tanker fire in Malta'}
    assert {entry['expiresAt'] for entry in queued} == {'2026-12-04T18:00:00Z'}
    for minutes in (15,30):
        before = len(raw.calls)
        desk.now = NOW + timedelta(minutes=minutes)
        # There is no social sweep on the intervening fast runs.
        tr_news.targeted_search(raw, [], desk.now, KEYS, desk, active=False)
        assert len(raw.calls) == before + 1
    assert [call[2]['params']['query'] for call in raw.calls] == ['tanker fire in Dover news','tanker fire in Genoa news','tanker fire in Malta news']
    assert desk.list('search_queue') == []
    # Drained queries preserve the original active-query 30-minute cache policy.
    cache_expiries = {value for (ns,key),value in desk.expiries.items() if ns == 'cache'}
    assert '2026-12-04T13:00:00Z' in cache_expiries


def test_unattempted_social_queries_expire_after_six_hours(monkeypatch):
    from datetime import timedelta
    no_sleep(monkeypatch)
    desk, raw = SearchDesk(), Fake(routes())
    tr_news.targeted_search(raw, ['tanker fire in Dover','stale port shutdown'], NOW, KEYS, desk, active=True)
    assert len(desk.list('search_queue')) == 1
    desk.now = NOW + timedelta(hours=6)
    assert desk.list('search_queue') == []  # Same expiry filtering as the desk API.
    before = len(raw.calls)
    found, errors = tr_news.targeted_search(raw, [], desk.now, KEYS, desk, active=True)
    assert found == [] and errors == [] and len(raw.calls) == before


def test_queued_social_queries_remain_isolated_from_live_desk(monkeypatch):
    from tr_desk import DeskClient
    from tr_site import SiteClient
    from test_tr_main import FakeSite
    no_sleep(monkeypatch)
    site_http = FakeSite()
    site = SiteClient(site_http, 'https://site.test', 'fixture')
    raw = Fake(routes())
    tr_news.targeted_search(raw, ['tanker fire in Dover','tanker fire in Genoa'], NOW, KEYS, DeskClient(site,dry=True), active=True)
    assert any(ns == 'dry:search_queue' for ns,key in site_http.desk)
    before = len(raw.calls)
    tr_news.targeted_search(raw, [], NOW, KEYS, DeskClient(site), active=True)
    assert len(raw.calls) == before
    tr_news.targeted_search(raw, [], NOW, KEYS, DeskClient(site,dry=True), active=True)
    assert len(raw.calls) == before + 1
    assert not any(ns == 'search_queue' for ns,key in site_http.desk)
