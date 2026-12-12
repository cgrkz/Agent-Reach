"""LinkedIn post links, LinkedIn job fields, X Articles, post-id times and wait times in meta."""

from unittest.mock import Mock

import pytest

from agent_reach.channels import linkedin, twitter
from agent_reach.runtime.result import ReachError

POST = "https://www.linkedin.com/posts/someone_ai-agents-activity-7534104146711502848-Q-ds"
UPDATE = "https://www.linkedin.com/feed/update/urn:li:activity:7534104146711502848/"


@pytest.mark.parametrize("url", [
    POST, UPDATE, "linkedin.com/feed/update/urn:li:activity:7534104146711502848",
    "https://www.linkedin.com/feed/update/urn%3Ali%3Aactivity%3A7534104146711502848/",
    "https://ca.linkedin.com/posts/someone_ai-agents-activity-7534104146711502848-Q-ds?utm_source=share",
])
def test_post_links_become_one_canonical_update_url(url):
    assert linkedin.post_url(url) == UPDATE


def test_ugc_post_links_keep_their_kind():
    assert linkedin.post_url("https://www.linkedin.com/posts/x_y-ugcPost-7500953346380292096-abcd") == \
        "https://www.linkedin.com/feed/update/urn:li:ugcPost:7500953346380292096/"


@pytest.mark.parametrize("url", ["https://www.linkedin.com/pulse/some-article-abc",
                                 "https://www.linkedin.com/feed/", "https://example.com/posts/x-activity-7534104146711502848"])
def test_other_links_are_not_posts(url):
    with pytest.raises(ReachError):
        linkedin.post_url(url)


def test_post_time_comes_from_the_post_id():
    assert linkedin.post_time("7534104146711502848") == "2026-12-03T04:00:05Z"
    assert linkedin.post_time("12345") is None
    assert linkedin.post_time("not-an-id") is None


@pytest.fixture
def page(monkeypatch):
    calls = []

    def run(site, url, script, *, timeout, login_hint="", mode="fresh"):
        calls.append({"site": site, "url": url, "mode": mode, "script": script})
        return page.result

    monkeypatch.setattr(linkedin, "opencli_page_api_available", lambda: True)
    monkeypatch.setattr(linkedin, "opencli_page_eval", run)
    monkeypatch.setattr(linkedin.LinkedInChannel, "_run", Mock(side_effect=AssertionError("no OpenCLI command for posts")))
    page.calls = calls
    return page


def test_post_read_returns_author_text_and_exact_date(page):
    page.result = {"kind": "ok", "author": "Some One", "author_url": "https://www.linkedin.com/in/someone/",
                   "headline": "Builds agents", "text": "Your AI agent needs help\n\nfrom another agent.",
                   "reshared_text": "", "reactions": "1,234", "comments": "56", "reposts": "7"}
    [item] = linkedin.LinkedInChannel()._read(target=POST, timeout=30)
    assert page.calls[0]["url"] == UPDATE and page.calls[0]["mode"] == "load"
    assert item["title"] == "Your AI agent needs help"
    assert item["author"] == "Some One"
    assert item["published_at"] == "2026-12-03T04:00:05Z"
    assert item["text"].startswith("Your AI agent needs help")
    assert item["raw"]["reactions"] == "1,234" and item["raw"]["id"] == "7534104146711502848"


def test_a_repost_without_commentary_shows_the_original_text(page):
    page.result = {"kind": "ok", "author": "Some One", "text": "", "reshared_text": "The original post"}
    [item] = linkedin.LinkedInChannel()._read(target=UPDATE, timeout=30)
    assert item["text"] == "The original post"


@pytest.mark.parametrize("kind,code", [("not-found", "NOT_FOUND"), ("login", "NEED_LOGIN"),
                                       ("rate-limited", "RATE_LIMITED"), ("malformed", "UPSTREAM_BROKEN")])
def test_post_page_problems_map_to_codes(page, kind, code):
    page.result = {"kind": kind}
    with pytest.raises(ReachError) as err:
        linkedin.LinkedInChannel()._read(target=UPDATE, timeout=30)
    assert err.value.code == code


def test_read_routes_post_links_and_pauses_them_on_their_own():
    ch = linkedin.LinkedInChannel()
    assert ch.reads(POST) and ch.reads(UPDATE)
    assert ch.health_key("read", {"target": UPDATE}) == "read:post"
    params = {"target": POST}
    ch.validate_params("read", params)
    assert params["target"] == UPDATE


def test_post_script_is_read_only_and_finds_the_card():
    js = linkedin._POST_JS
    assert "expandable-text-box" in js and "feed post" in js and "post not found" in js
    for verb in (".click(", "submit", "fetch(", "dispatchEvent"):
        assert verb not in js


def test_job_search_items_get_company_text_and_listing_date():
    item = linkedin._job_item({"title": "AI Engineer", "url": "https://www.linkedin.com/jobs/view/1",
                               "author": None, "published_at": None, "text": None,
                               "raw": {"company": "OpenAI", "location": "San Francisco, CA (On-site)",
                                       "listed": "2026-11-27", "salary": "$197K/yr - $280K/yr"}})
    assert item["author"] == "OpenAI"
    assert item["published_at"] == "2026-11-27"
    assert item["text"] == ("OpenAI\nLocation: San Francisco, CA (On-site)\nSalary: $197K/yr - $280K/yr\n"
                            "Listed: 2026-11-27")


def test_job_search_keeps_a_relative_listing_out_of_published_at():
    item = linkedin._job_item({"raw": {"company": "X", "listed": "3 days ago"}, "published_at": None})
    assert item["published_at"] is None and "Listed: 3 days ago" in item["text"]


# ── X ──

def test_x_post_time_from_snowflake_id():
    assert twitter._post_time("2130158937249108258") == "2026-12-08T04:34:01Z"
    assert twitter._post_time("20") is None


def test_x_profile_joined_date_is_iso():
    item = twitter._profile_item({"raw": {"screen_name": "ClaudeDevs", "name": "ClaudeDevs",
                                          "created_at": "Thu Feb 19 16:19:46 +0000 2026"}})
    assert item["published_at"] == "2026-02-19T16:19:46Z"
    assert "Joined: 2026-02-19T16:19:46Z" in item["text"]


LINK_POST = {"raw": {"id": "2130158937249108258", "author": "NeoAIForecast", "text": "https://t.co/o3F5elRRGh",
                     "has_media": False, "card": None, "quoted_tweet": None,
                     "created_at": "Tue Dec 08 04:34:01 +0000 2026"},
             "text": "https://t.co/o3F5elRRGh", "url": "https://x.com/NeoAIForecast/status/2130158937249108258",
             "published_at": "Tue Dec 08 04:34:01 +0000 2026"}


def test_only_bare_link_posts_may_carry_an_article():
    assert twitter._may_carry_article(LINK_POST)
    assert not twitter._may_carry_article({**LINK_POST, "raw": {**LINK_POST["raw"], "text": "see https://t.co/x"}})
    assert not twitter._may_carry_article({**LINK_POST, "raw": {**LINK_POST["raw"], "card": {"title": "x"}}})
    assert not twitter._may_carry_article({**LINK_POST, "raw": {**LINK_POST["raw"], "has_media": "True"}})


@pytest.fixture
def x_warm(monkeypatch):
    calls = []
    monkeypatch.setattr(twitter, "opencli_adapter_available", lambda site, name: True)
    monkeypatch.setattr(twitter, "opencli_call", Mock(side_effect=AssertionError("CLI must not run")))

    def adapter(site, name, kwargs, *, timeout, login_hint, stop=None, skip_goto=""):
        calls.append((name, kwargs, skip_goto))
        return x_warm.answers[name]

    monkeypatch.setattr(twitter, "opencli_warm_adapter", adapter)
    x_warm.calls = calls
    return x_warm


def test_read_of_an_article_post_returns_the_article(x_warm):
    x_warm.answers = {"thread": [LINK_POST["raw"]],
                      "article": [{"title": "Running agents locally", "author": "NeoAIForecast",
                                   "content": "# Running agents locally\n\nLong text.",
                                   "url": "https://x.com/NeoAIForecast/status/2130158937249108258"}]}
    [item] = twitter.TwitterChannel()._opencli_read(target=LINK_POST["url"], timeout=30)
    assert item["title"] == "Running agents locally"
    assert item["text"].startswith("# Running agents locally")
    assert item["raw"]["post_text"] == "https://t.co/o3F5elRRGh"
    assert item["published_at"] == "2026-12-08T04:34:01Z"
    assert x_warm.calls[1] == ("article", {"tweet-id": "2130158937249108258"}, r"^https://x\.com/i/status/\d+$")


def test_read_of_a_plain_link_post_stays_a_post(monkeypatch, x_warm):
    x_warm.answers = {"thread": [LINK_POST["raw"]]}

    def no_article(site, name, kwargs, **k):
        if name == "article":
            raise ReachError("UPSTREAM_BROKEN", "Tweet has no article content")
        return x_warm.answers[name]

    monkeypatch.setattr(twitter, "opencli_warm_adapter", no_article)
    [item] = twitter.TwitterChannel()._opencli_read(target=LINK_POST["url"], timeout=30)
    assert item["text"] == "https://t.co/o3F5elRRGh" and item["title"] is None


def test_article_reader_fills_the_date_from_the_post_id(x_warm):
    x_warm.answers = {"article": [{"title": "T", "author": "a", "content": "body",
                                   "url": "https://x.com/a/status/2130158937249108258"}]}
    [item] = twitter.TwitterChannel()._opencli_article(target="2130158937249108258", timeout=30)
    assert item["published_at"] == "2026-12-08T04:34:01Z"


# ── meta ──

def test_waits_go_into_meta():
    from agent_reach.runtime.result import envelope
    out = envelope(channel="x", action="y", elapsed_ms=5, waits={"queue_ms": 3, "pace_ms": 0})
    assert out["meta"] == {"elapsed_ms": 5, "attempts": [], "queue_ms": 3, "pace_ms": 0}
