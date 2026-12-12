import copy
from datetime import datetime, timezone

import pytest

import tr_gates
from tr_gates import check_story
from tr_links import LinkResult

TEXT_A = ("The tanker Aurora was seized near Suez Canal on 3 December 2026. Officials said 1,200 tonnes of fuel "
          "were aboard and the vessel is 3.5 years old.")
TEXT_B = "Reuters reports the Aurora was held at Suez Canal. The ship carried 1200 tonnes."


def src(url="https://a.com/news/1", text=TEXT_A, published="2026-12-03", ok=True):
    return LinkResult(url, url, 200 if ok else 404, ok, "HTTP", text, published)


SOURCES = [src(), src("https://www.b.co.uk/world/2", TEXT_B, "2026-12-04")]
EVENT = "2026-12-04"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
REL_URL = "https://www.marineradar.com/trends/old-story"


def draft(**kw):
    d = {
        "title": "Tanker Aurora seized at Suez Canal",
        "summary": "Officials held the tanker Aurora near the Suez Canal with 1,200 tonnes of fuel aboard.",
        "paragraphs": ["A outlet report says the Aurora was seized near the Suez Canal on 3 December 2026.",
                       "About 1200 tonnes of fuel were aboard."],
        "subjects": [{"kind": "keyword", "value": "Aurora"}, {"kind": "place", "value": "Suez Canal"}],
        "social": {"x": "Tanker seized", "instagram": "Tanker seized", "forum": "Tanker seized"},
        "follow_up_of": None,
    }
    d.update(kw)
    return d


def run(d=None, sources=SOURCES, index=(), related_texts=None, event=EVENT, now=NOW, lead_dates=None):
    return check_story(d or draft(), sources=sources, index=list(index), related_texts=related_texts or {},
                       event_date=event, now=now, lead_dates=lead_dates)


def fails(d=None, gate=None, **kw):
    f, _ = run(d, **kw)
    return [x for x in f if gate is None or x.startswith(gate + ": ")]


def test_a_clean_draft_passes():
    f, cleaned = run()
    assert f == []
    assert cleaned["subjects"] == draft()["subjects"]


def test_does_not_mutate_input():
    d = draft(subjects=[{"kind": "place", "value": "Mars"}])
    before = copy.deepcopy(d)
    run(d)
    assert d == before


def test_title_gate():
    assert fails(draft(title="x" * 61), "title")
    assert not fails(draft(title="x" * 60), "title")


def test_summary_gate():
    assert fails(draft(summary="y" * 161), "summary")
    assert not fails(draft(summary="y" * 160), "summary")


def test_style_gate_flags_each_hard_rule():
    bad = ["It will delve into it.", "The port serves as a hub.", "Seized, highlighting the risk.",
           "Moreover it sank.", "Overall it sank.", "It sank — fast.", "It sank – fast.",
           "The “ship” sank.", "**Bold** text.", "# Head", "It sank!", "It sank \U0001F6A2.",
           "It is not only big.", "Experts say so.", "A robust ship."]
    for p in bad:
        f = fails(draft(paragraphs=[p]), "style")
        assert f, p
        assert f[0].startswith("style: ")


def test_style_gate_covers_title_summary_social():
    assert fails(draft(title="Big robust ship"), "style")
    assert fails(draft(summary="Seized!"), "style")
    assert fails(draft(social={"x": "ok", "instagram": "ok", "forum": "Moreover"}), "style")


def test_style_gate_passes_clean_text_and_word_boundaries():
    assert not fails(draft(paragraphs=["The overalls were robustly stored."]), "style")


def test_sources_gate_needs_two():
    assert fails(sources=[SOURCES[0]], gate="sources")


def test_sources_gate_needs_ok():
    assert fails(sources=[SOURCES[0], src("https://b.com/x", ok=False)], gate="sources")


def test_sources_gate_needs_two_domains():
    assert fails(sources=[SOURCES[0], src("https://www.a.com/other")], gate="sources")
    assert not fails(sources=SOURCES, gate="sources")


def test_sources_gate_published_within_7_days():
    old = src("https://b.com/x", TEXT_B, "2026-11-20")
    assert fails(sources=[SOURCES[0], old], gate="sources")
    edge = src("https://b.com/x", TEXT_B, "2026-11-27")
    assert not fails(sources=[SOURCES[0], edge], gate="sources")
    none = src("https://b.com/x", TEXT_B, None)
    assert not fails(sources=[SOURCES[0], none], gate="sources")


def test_an_unsupported_number_fails():
    f = fails(draft(paragraphs=["The Aurora carried 9,999 tonnes near the Suez Canal."]), "facts")
    assert f and "9999" in f[0]


def test_numbers_normalise_separators_decimals_and_dates():
    ok = draft(title="Aurora, 3.5 years old", summary="Seized 3 December 2026 with 1,200 tonnes",
               paragraphs=["1200 tonnes"])
    assert not fails(ok, "facts")
    assert fails(draft(paragraphs=["It is 3.6 years old."]), "facts")
    assert fails(draft(paragraphs=["It is 35 years old."]), "facts")


def test_link_urls_are_not_checked_for_digits():
    idx = [{"slug": "old-story-2099", "title": "t", "publishedAt": "2026-01-01T00:00:00Z", "eventDate": None,
            "subjects": [], "sourceUrls": []}]
    d = draft(paragraphs=["See [earlier](https://www.marineradar.com/trends/old-story-2099) for the Aurora."])
    assert not fails(d, "facts", index=idx, related_texts={"old-story-2099": "x"})


def test_an_unsupported_subject_is_removed_and_the_rest_pass():
    d = draft(subjects=[{"kind": "keyword", "value": "AURORA"}, {"kind": "place", "value": "Rotterdam"},
                        {"kind": "place", "value": "Suez"}])
    f, cleaned = run(d)
    assert f == []
    assert [s["value"] for s in cleaned["subjects"]] == ["AURORA", "Suez"]


def test_subject_match_is_whole_word():
    f, cleaned = run(draft(subjects=[{"kind": "place", "value": "Aur"}, {"kind": "place", "value": "Suez Canal"}]))
    assert [s["value"] for s in cleaned["subjects"]] == ["Suez Canal"]


def test_no_supported_subject_fails():
    f = fails(draft(subjects=[{"kind": "place", "value": "Rotterdam"}]), "facts")
    assert f == ["facts: no supported subject"]


REL = {"slug": "old-story", "title": "Old", "publishedAt": "2026-11-01T00:00:00Z", "eventDate": "2026-11-01",
       "subjects": [{"kind": "place", "value": "Hormuz"}], "sourceUrls": ["https://z.com/old"]}


def linked(anchor="the earlier seizure", url=REL_URL):
    return draft(paragraphs=[f"The Aurora was seized near the Suez Canal, see [{anchor}]({url}).", "Fuel: 1200 tonnes."])


def test_links_gate_passes_valid_link():
    assert not fails(linked(), "links", index=[REL], related_texts={"old-story": "text"})


def test_links_gate_does_not_require_a_link():
    assert not fails(gate="links", index=[REL], related_texts={"old-story": "text"})
    assert not fails(gate="links", index=[REL], related_texts={})


def test_links_gate_rejects_foreign_and_unknown_links():
    for url in ("https://example.com/trends/old-story", "https://www.marineradar.com/trends/old-story?x=1",
                "https://www.marineradar.com/blog/old-story", "http://www.marineradar.com/trends/old-story"):
        assert fails(linked(url=url), "links", index=[REL], related_texts={"old-story": "t"}), url
    assert fails(linked(url="https://www.marineradar.com/trends/missing"), "links", index=[REL],
                 related_texts={"old-story": "t"})


def test_links_gate_rejects_bare_urls():
    d = draft(paragraphs=["See https://example.com now for the Aurora."])
    assert fails(d, "links")


def test_links_gate_anchor_numbers_and_months():
    rt = {"old-story": "Seized in March 2026 with 12 crew."}
    assert not fails(linked("March seizure of 12 crew"), "links", index=[REL], related_texts=rt)
    assert fails(linked("the 13 crew"), "links", index=[REL], related_texts=rt)
    assert fails(linked("the April seizure"), "links", index=[REL], related_texts=rt)


def idx_story(**kw):
    d = {"slug": "prev", "title": "t", "publishedAt": "2026-12-01T00:00:00Z", "eventDate": "2026-12-03",
         "subjects": ["suez canal"], "sourceUrls": []}
    d.update(kw)
    return d


def test_repeat_gate_source_url_in_index():
    f = fails(gate="repeat", index=[idx_story(subjects=[], sourceUrls=["https://a.com/news/1"])])
    assert f and f[0].startswith("repeat: ")
    assert not fails(gate="repeat", index=[idx_story(subjects=[], sourceUrls=["https://a.com/other"])])


def test_repeat_gate_shared_subject_within_two_days():
    assert fails(gate="repeat", index=[idx_story()])
    assert fails(gate="repeat", index=[idx_story(eventDate="2026-12-02")])
    assert not fails(gate="repeat", index=[idx_story(eventDate="2026-12-01")])


def test_repeat_gate_uses_published_at_when_event_date_null():
    assert fails(gate="repeat", index=[idx_story(eventDate=None, publishedAt="2026-12-03T10:00:00Z")])
    assert not fails(gate="repeat", index=[idx_story(eventDate=None, publishedAt="2026-11-20T10:00:00Z")])


def test_repeat_gate_needs_shared_subject_and_allows_declared_follow_up():
    assert not fails(gate="repeat", index=[idx_story(subjects=["hormuz"])])
    assert not fails(draft(follow_up_of="prev"), "repeat", index=[idx_story()])
    assert fails(draft(follow_up_of="other"), "repeat", index=[idx_story()])


def test_repeat_gate_compares_cleaned_subjects():
    d = draft(subjects=[{"kind": "place", "value": "Suez Canal"}, {"kind": "place", "value": "Rotterdam"}])
    assert fails(d, "repeat", index=[idx_story(subjects=["rotterdam"])]) == []


def test_social_numbers_are_checked():
    assert fails(draft(social={"x": "Seized 777 tonnes", "instagram": "ok", "forum": "ok"}), "facts")
    assert not fails(draft(social={"x": "Seized 1200 tonnes", "instagram": "ok", "forum": "ok"}), "facts")


def test_repeat_gate_url_variants():
    for u in ("http://a.com/news/1", "https://www.a.com/news/1", "https://A.com/news/1/",
              "https://a.com/news/1#top", "https://a.com/news/1?utm_source=x&fbclid=2&gclid=3"):
        assert fails(gate="repeat", index=[idx_story(subjects=[], sourceUrls=[u])]), u
    assert not fails(gate="repeat", index=[idx_story(subjects=[], sourceUrls=["https://a.com/news/1?id=5"])])
    assert not fails(gate="repeat", index=[idx_story(subjects=[], sourceUrls=["https://a.com/news/12"])])


def test_repeat_gate_query_order_kept_and_final_url_match():
    s = LinkResult("https://short.com/x", "http://www.a.com/news/1?utm_medium=m", 200, True, "", TEXT_A, "2026-12-03")
    assert fails(sources=[s, SOURCES[1]], gate="repeat", index=[idx_story(subjects=[], sourceUrls=["https://a.com/news/1"])])
    s2 = src("https://a.com/p?a=1&b=2")
    assert fails(sources=[s2, SOURCES[1]], gate="repeat",
                 index=[idx_story(subjects=[], sourceUrls=["https://www.a.com/p?a=1&utm_x=1&b=2"])])
    assert not fails(sources=[s2, SOURCES[1]], gate="repeat",
                     index=[idx_story(subjects=[], sourceUrls=["https://a.com/p?b=2&a=1"])])


def test_style_hyphen_boundary_and_link_urls():
    assert fails(draft(paragraphs=["A non-comprehensive list."]), "style")
    d = draft(paragraphs=["See [earlier](https://www.marineradar.com/trends/robust-seizure) for the Aurora."])
    assert not fails(d, "style")


def test_invalid_event_date_fails_closed():
    assert fails(gate="sources", event="soon") == ["sources: invalid event_date"]


def test_repeat_with_undated_shared_subject_counts():
    assert fails(gate="repeat", index=[idx_story(eventDate=None, publishedAt=None)])


def test_empty_domains_do_not_count():
    s = [src("https://a.com/news/1"), src("not a url")]
    assert fails(sources=s, gate="sources")


def _same(a, b):
    return tr_gates._norm_url(a) == tr_gates._norm_url(b)


def test_norm_url_bad_port_fails_closed():
    d = draft()
    s = src("http://a.com:abc/x")
    f, _ = run(d, sources=[s, SOURCES[1]], index=[idx_story(subjects=[], sourceUrls=["http://a.com:abc/x"])])
    assert any(x.startswith("repeat: ") for x in f)
    f, _ = run(d, sources=[s, SOURCES[1]], index=[idx_story(subjects=[], sourceUrls=["https://a.com/x"])])
    assert not any(x.startswith("repeat: ") for x in f)


def test_norm_url_site_equivalences():
    assert _same("https://a.com:443/p", "http://a.com:80/p")
    assert not _same("https://a.com:8080/p", "https://a.com/p")
    assert _same("https://a.com/p?q=b%20c", "https://a.com/p?q=b+c")
    assert _same("https://a.com/p?a", "https://a.com/p?a=")
    assert _same("https://a.com/x/../p/./", "https://a.com/p")
    assert _same("https://B\u00fccher.de/p", "https://xn--bcher-kva.de/p")
    assert not _same("https://a.com/p?b=1&a=2", "https://a.com/p?a=2&b=1")


def test_sources_gate_stale_published_date_fails_against_now():
    # within 7 days of the event, but more than 7 days before the run
    f = fails(gate="sources", sources=[SOURCES[0], src("https://b.com/x", TEXT_B, "2026-11-26")],
              event="2026-11-30")
    assert f and f[0].startswith("sources: stale source")
    assert "2026-11-26" in f[0]
    edge = src("https://b.com/x", TEXT_B, "2026-11-27")
    assert not fails(gate="sources", sources=[SOURCES[0], edge], event="2026-11-30")


def test_sources_gate_stale_lead_date_fails_against_now():
    undated = [SOURCES[0], src("https://www.b.co.uk/world/2", TEXT_B, None)]
    f = fails(gate="sources", sources=undated, lead_dates=["2026-12-03", "2026-11-26"])
    assert f and f[0].startswith("sources: stale source") and "2026-11-26" in f[0]
    assert not fails(gate="sources", lead_dates=["2026-11-27", None])
    assert not fails(gate="sources", lead_dates=[None, None])


def test_sources_gate_undated_source_passes_the_freshness_check():
    undated = [src(published=None), src("https://www.b.co.uk/world/2", TEXT_B, None)]
    assert not fails(gate="sources", sources=undated)


def test_facts_gate_reads_only_what_claude_saw():
    far = TEXT_A + " " + "x" * 6000 + " The Aurora carried 4321 tonnes past Port Said."
    sources = [src(text=far), SOURCES[1]]
    f = fails(draft(paragraphs=["The Aurora carried 4321 tonnes near the Suez Canal."]), "facts", sources=sources)
    assert f and "4321" in f[0]
    f2, cleaned = run(draft(subjects=[{"kind": "keyword", "value": "Aurora"},
                                      {"kind": "place", "value": "Port Said"}]), sources=sources)
    assert [s["value"] for s in cleaned["subjects"]] == ["Aurora"]


def test_links_gate_rejects_an_empty_anchor():
    for anchor in ("", "   "):
        f = fails(linked(anchor=anchor), "links", index=[REL], related_texts={"old-story": "text"})
        assert f and "empty anchor" in f[0], repr(anchor)


# ---- event date ---------------------------------------------------------

def test_event_date_written_in_a_source_passes():
    # TEXT_A says "3 December 2026"; neither source was published that day
    srcs = [src(published="2026-12-04"), src("https://www.b.co.uk/world/2", TEXT_B, "2026-12-04")]
    assert not [f for f in run(sources=srcs, event="2026-12-03")[0] if f.startswith("date")]


@pytest.mark.parametrize("phrase", ["on November 28", "on Nov. 28", "on Nov 28th", "on 28 November",
                                    "on the 28th of November", "dated 2026-11-28"])
def test_event_date_phrasings(phrase):
    s = src(text=f"Armed men took the ship {phrase}, officials said.", published="2026-12-04")
    assert tr_gates._gate_event_date("2026-11-28", [s]) is None


def test_event_date_on_a_named_weekday_before_publication_passes():
    s = src(text="Armed men boarded the ship on Saturday, the agency said.", published="2026-12-02")
    assert tr_gates._gate_event_date("2026-11-28", [s]) is None  # 28 Nov 2026 is a Saturday
    assert tr_gates._gate_event_date("2026-11-27", [s])  # a Friday: not named


def test_event_date_that_no_source_supports_fails():
    s = src(text="Armed men took the ship on November 28, officials said.", published="2026-12-04")
    assert tr_gates._gate_event_date("2026-12-02", [s]) == "date: event date 2026-12-02 is not supported by any source"
    assert tr_gates._gate_event_date("2026-11-08", [s]), "Nov 28 must not match Nov 8"
    assert tr_gates._gate_event_date("2026-11-02", [s]), "Nov 28 must not match Nov 2"


def test_declared_follow_up_requires_the_predecessor_link_in_story_text():
    assert fails(draft(follow_up_of='old-story'), 'links', index=[REL]) == [
        'links: follow-up must link to predecessor: old-story']
    unrelated = {**REL, 'slug': 'another-story'}
    d = linked(url=tr_gates.SITE_TREND + 'another-story')
    d['follow_up_of'] = 'old-story'
    assert fails(d, 'links', index=[REL, unrelated]) == [
        'links: follow-up must link to predecessor: old-story']
    d = linked()
    d['follow_up_of'] = 'old-story'
    assert not fails(d, 'links', index=[REL])


@pytest.mark.parametrize('field', ['modified', 'development_date'])
def test_fresh_source_modification_overrides_older_lead_date(field):
    updated = src('https://b.com/correction', TEXT_B, '2026-11-20')
    setattr(updated, field, '2026-12-04T11:00:00Z')
    assert not fails(gate='sources', sources=[SOURCES[0], updated],
                     lead_dates=['2026-12-03', '2026-11-20'])


def test_fresh_lead_date_overrides_older_page_metadata_for_run_freshness():
    old_page = src('https://b.com/news', TEXT_B, '2026-11-26')
    assert not fails(gate='sources', sources=[SOURCES[0], old_page], event='2026-11-30',
                     lead_dates=['2026-12-03', '2026-12-04'])
