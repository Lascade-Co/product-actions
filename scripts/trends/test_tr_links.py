import json

import requests

import tr_links
from tr_testkit import Fake, Resp

BODY = ("The tanker was seized by naval forces on Thursday after it left port, officials said. " * 6)


def page(extra_head="", body=BODY, title="Tanker seized"):
    return Resp(200, text=f"<html><head><title>{title}</title>{extra_head}</head>"
                          f"<body><nav>Home World</nav><script>var x=1;</script><p>{body}</p>"
                          f"<footer>Copyright</footer></body></html>")


def check(routes, url="https://news.example.com/world/2026/tanker-seized", source=True, monkeypatch=None):
    if monkeypatch:
        monkeypatch.setattr(tr_links, "_sleep", lambda s: None)
    return tr_links.check_url(Fake(routes), url, source=source)


def test_live_page_text_is_readable_and_chrome_stripped(monkeypatch):
    r = check({"news.example.com": page()}, monkeypatch=monkeypatch)
    assert r.ok and r.status == 200 and "seized by naval forces" in r.text
    assert "Copyright" not in r.text and "var x" not in r.text and "Home World" not in r.text


NEWS_SHELL = """
<html><head><title>Freighter runs aground off the coast of Istanbul</title>
<meta property="og:type" content="article">
<meta property="article:published_time" content="2026-12-03T08:15:00Z"></head>
<body><div class="language-menu">Türkçe English العربية Français Русский Español
Bahasa Indonesia Bosanski Македонски Shqip فارسی اردو</div>
<div role="navigation">World Economy Politics Sports Health Technology Culture</div>
<main><article><header><h1>Freighter runs aground off the coast of Istanbul</h1>
<time>03.12.2026</time></header>{body}</article></main>
<div class="site-footer">About us Contact Careers Privacy policy Terms of use
Subscriptions RSS News archive All rights reserved. No reproduction without permission.</div>
</body></html>"""


def test_news_shell_with_language_menu_and_no_article_is_not_evidence():
    html = NEWS_SHELL.format(body="")
    result = check({"news.example.com": Resp(200, text=html)})
    assert not result.ok and result.blocked and not result.text
    assert check({"news.example.com": Resp(200, text=html)}, source=False).ok


def test_headline_or_link_directory_alone_is_not_evidence():
    headline = "Freighter runs aground off Istanbul as rescue operations continue in heavy seas"
    for html in (f"<title>{headline}</title><h1>{headline}</h1><h2>{headline}</h2>",
                 f'<title>{headline}</title><div>{headline}</div>',
                 f'<div class="story-headline">{headline}</div>',
                 f'<div><a href="/news/story">{headline}</a></div>' * 6,
                 f"<nav>{headline * 4}</nav><footer>{headline}</footer>"):
        result = check({"news.example.com": Resp(200, text=html)})
        assert not result.ok and result.blocked


def test_news_body_keeps_headline_and_inline_link_without_menus():
    html = NEWS_SHELL.format(body=f'<p>According to the <a href="/port">port authority</a>, {BODY}</p>')
    result = check({"news.example.com": Resp(200, text=html)})
    assert result.ok and result.published == "2026-12-03T08:15:00Z"
    assert result.text.count("Freighter runs aground") == 1
    assert "port authority" in result.text
    assert not any(word in result.text for word in ("Türkçe", "Economy", "Privacy"))


def test_body_layout_classes_do_not_remove_article_or_keep_sidebar():
    for layout in ("no-sidebar", "has-sidebar", "footer-on-bottom"):
        html = (f'<body class="single {layout}"><p>{BODY}</p>'
                '<div class="sidebar">More stories</div></body>')
        result = check({"news.example.com": Resp(200, text=html)})
        assert result.ok and result.text == BODY.strip(), layout


def test_large_inline_styles_before_entry_content_and_bounded_parse():
    for size, expected in ((650_000, True), (1_100_000, False)):
        html = (f'<head><style>{"x" * size}</style></head><body><article>Other news</article>'
                f'<main><article><div class="entry-content"><p>{BODY}</p></div></article></main></body>')
        result = check({"news.example.com": Resp(200, text=html)})
        assert result.ok is expected
        assert result.text == (BODY.strip() if expected else "")


def test_related_posts_do_not_supply_evidence_inside_entry_content():
    page = ('<main><div class="entry-content"><p>' + BODY + '</p>'
            '<div><h3>Related Articles</h3><p>Accident elsewhere killed two people.</p></div></div></main>')
    result = check({'news.example.com':Resp(200, text=page)})
    assert result.ok and result.text == BODY.strip()


def test_main_body_paragraphs_not_nested_menus_supply_evidence():
    html = ('<main><div class="body"><div><p>Markets Shipping Jobs ' + 'News ' * 30 + '</p></div>'
            '<p>{prose}</p></div></main>')
    for prose in (BODY, '<a href="/story">Read more stories</a>'):
        result = check({"news.example.com": Resp(200, text=html.format(prose=prose))})
        assert result.ok is (prose == BODY)
        assert result.text == (BODY.strip() if prose == BODY else "")


def test_brief_official_alert_is_evidence_without_padding():
    alert = "Port closed to inbound traffic at 0600 UTC due to fog. Vessels must wait offshore."
    html = f'<main class="lang-en"><h1>Harbour notice 12</h1><p>{alert}</p></main>'
    result = check({"news.example.com": Resp(200, text=html)})
    assert result.ok and alert in result.text


def test_text_capped_at_20000(monkeypatch):
    r = check({"news.example.com": page(body="word " * 30000)}, monkeypatch=monkeypatch)
    assert len(r.text) == 20000


def test_404_dead(monkeypatch):
    r = check({"news.example.com": Resp(404)}, monkeypatch=monkeypatch)
    assert not r.ok and not r.blocked and "404" in r.reason


def test_403_blocked(monkeypatch):
    r = check({"news.example.com": Resp(403)}, monkeypatch=monkeypatch)
    assert not r.ok and r.blocked and r.status == 403


def test_5xx_retried_once_then_blocked(monkeypatch):
    f = Fake({"news.example.com": Resp(503)})
    monkeypatch.setattr(tr_links, "_sleep", lambda s: None)
    r = tr_links.check_url(f, "https://news.example.com/world/a-story", source=True)
    assert r.blocked and len(f.calls) == 2


def test_timeout_blocked(monkeypatch):
    r = check({"news.example.com": requests.Timeout("t")}, monkeypatch=monkeypatch)
    assert r.blocked and not r.ok


def test_dns_failure_dead(monkeypatch):
    err = requests.ConnectionError("Failed to resolve 'news.example.com' (Name or service not known)")
    r = check({"news.example.com": err}, monkeypatch=monkeypatch)
    assert not r.ok and not r.blocked and "resolve" in r.reason


def test_homepage_source_dead_without_a_request():
    f = Fake({})
    r = tr_links.check_url(f, "https://news.example.com/", source=True)
    assert not r.ok and f.calls == []
    assert not tr_links.check_url(f, "https://news.example.com/world", source=True).ok


def test_homepage_lead_is_not_rejected_for_shallow_path(monkeypatch):
    r = check({"news.example.com": page()}, url="https://news.example.com/", source=False,
              monkeypatch=monkeypatch)
    assert r.ok


def test_social_host_source_dead_but_lead_allowed(monkeypatch):
    f = Fake({"reddit.com": page()})
    r = tr_links.check_url(f, "https://www.reddit.com/r/ships/comments/abc/tanker", source=True)
    assert not r.ok and "aggregator" in r.reason and f.calls == []
    monkeypatch.setattr(tr_links, "_sleep", lambda s: None)
    assert tr_links.check_url(f, "https://www.reddit.com/r/ships/comments/abc/tanker", source=False).ok


def test_wrapper_unwrapped_to_target(monkeypatch):
    wrapped = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AbC123"
    r = check({wrapped: Resp(302, headers={"location": "https://gcaptain.com/ship-seized-off-oman"}),
               "gcaptain.com": page()}, url=wrapped, monkeypatch=monkeypatch)
    assert r.ok and r.final_url == "https://gcaptain.com/ship-seized-off-oman" and r.url == wrapped


def test_wrapper_that_never_resolves_is_not_an_outlet(monkeypatch):
    wrapped = "https://news.google.com/rss/articles/CBMi"
    r = check({"news.google.com": page()}, url=wrapped, monkeypatch=monkeypatch)
    assert not r.ok


def test_soft_404_dead(monkeypatch):
    r = check({"news.example.com": page(body="Sorry, we can't find that page. " + "Try the menu. " * 30,
                                        title="Oops")}, monkeypatch=monkeypatch)
    assert not r.ok and "not found" in r.reason


def test_article_markup_vetoes_soft_404(monkeypatch):
    head = '<meta property="og:type" content="article">'
    r = check({"news.example.com": page(extra_head=head, body=BODY + " The page not found error hit users.")},
              monkeypatch=monkeypatch)
    assert r.ok


def test_published_date_from_json_ld(monkeypatch):
    ld = json.dumps({"@context": "https://schema.org", "@graph": [
        {"@type": "NewsArticle", "datePublished": "2026-12-03T08:15:00+00:00"}]})
    r = check({"news.example.com": page(extra_head=f'<script type="application/ld+json">{ld}</script>')},
              monkeypatch=monkeypatch)
    assert r.ok and r.published == "2026-12-03T08:15:00+00:00"


def test_published_date_from_meta(monkeypatch):
    head = '<meta property="article:published_time" content="2026-12-02T01:00:00Z">'
    r = check({"news.example.com": page(extra_head=head)}, monkeypatch=monkeypatch)
    assert r.published == "2026-12-02T01:00:00Z"


def test_deep_url_redirecting_to_root_dead(monkeypatch):
    r = check({"news.example.com/world": Resp(301, headers={"location": "https://news.example.com/"})},
              monkeypatch=monkeypatch)
    assert not r.ok and "redirects to" in r.reason


def test_more_than_five_redirects_dead(monkeypatch):
    f = Fake({"news.example.com": Resp(302, headers={"location": "https://news.example.com/world/next-story"})})
    monkeypatch.setattr(tr_links, "_sleep", lambda s: None)
    r = tr_links.check_url(f, "https://news.example.com/world/a-story", source=True)
    assert not r.ok and "redirects" in r.reason and len(f.calls) == 6


def test_search_url_dead():
    assert not tr_links.check_url(Fake({}), "https://news.example.com/search?q=tanker", source=False).ok


def test_near_empty_body_blocked(monkeypatch):
    r = check({"news.example.com": Resp(200, text="<html><body>Enable JS</body></html>")},
              monkeypatch=monkeypatch)
    assert r.blocked and not r.ok


def test_user_agent_and_timeout_sent(monkeypatch):
    f = Fake({"news.example.com": page()})
    tr_links.check_url(f, "https://news.example.com/world/a-story", source=True)
    kw = f.calls[0][2]
    assert kw["headers"]["User-Agent"].startswith("Mozilla/5.0 (compatible; MarineRadarBot/1.0")
    assert kw["timeout"] == 20 and kw["allow_redirects"] is False


def test_410_451_400_dead_401_402_blocked(monkeypatch):
    for st in (410, 451, 400):
        r = check({"news.example.com": Resp(st)}, monkeypatch=monkeypatch)
        assert not r.ok and not r.blocked, st
    for st in (401, 402):
        r = check({"news.example.com": Resp(st)}, monkeypatch=monkeypatch)
        assert r.blocked and not r.ok, st


def test_page_wrapped_in_form_is_not_near_empty(monkeypatch):
    html = f"<html><body><form><p>{BODY}</p></form></body></html>"
    r = check({"news.example.com": Resp(200, text=html)}, monkeypatch=monkeypatch)
    assert r.ok and not r.blocked
    assert r.text.startswith("The tanker was seized")


def test_site_name_from_og_meta(monkeypatch):
    head = '<meta property="og:site_name" content=" The Jerusalem Post ">'
    r = check({"news.example.com": page(extra_head=head)}, monkeypatch=monkeypatch)
    assert r.ok and r.site_name == "The Jerusalem Post"


def test_site_name_from_json_ld_publisher(monkeypatch):
    ld = json.dumps({"@type": "NewsArticle", "publisher": {"@type": "Organization", "name": "ABC News"}})
    r = check({"news.example.com": page(extra_head=f'<script type="application/ld+json">{ld}</script>')},
              monkeypatch=monkeypatch)
    assert r.site_name == "ABC News"


def test_site_name_rejects_urls_and_long_text():
    assert tr_links.site_name('<meta property="og:site_name" content="https://www.example.com">') == ""
    assert tr_links.site_name('<meta property="og:site_name" content="www.example.com">') == ""
    assert tr_links.site_name(f'<meta property="og:site_name" content="{"x" * 61}">') == ""
    assert tr_links.site_name("<html><head></head></html>") == ""


def test_date_modified_is_retained_separately_from_old_publication():
    head = '<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-11-27T08:00:00Z","dateModified":"2026-12-05T11:00:00Z"}</script>'
    r = check({"news.example.com": page(extra_head=head)})
    assert r.published == "2026-11-27T08:00:00Z"
    assert r.modified == "2026-12-05T11:00:00Z"


def test_real_ukmto_pdf_is_readable_source():
    from pathlib import Path
    response = Resp(headers={"Content-Type": "application/pdf"})
    response.content = (Path(__file__).parent / "fixtures/ukmto_advisory_023-25.pdf").read_bytes()
    r = check({"ukmto.org": response}, url="https://www.ukmto.org/products/20250616-advisory.pdf")
    assert r.ok
    assert "UKMTO" in r.text and "023" in r.text
    assert "interference" in r.text.lower()


def test_malformed_pdf_is_blocked_without_crashing():
    response = Resp(headers={"Content-Type": "application/pdf"})
    response.content = b"%PDF-broken"
    r = check({"ukmto.org": response}, url="https://www.ukmto.org/products/advisory.pdf")
    assert not r.ok and r.blocked and "PDF" in r.reason
