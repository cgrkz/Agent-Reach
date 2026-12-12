"""Research read actions on LinkedIn and X: arguments, normalized items, read-only guarantee."""

import re

import pytest

from agent_reach.channels import _opencli_site, linkedin, twitter
from agent_reach.channels.linkedin import LinkedInChannel, company_url, profile_url
from agent_reach.channels.twitter import TwitterChannel
from agent_reach.channels.web import WebChannel
from agent_reach.runtime import state
from agent_reach.runtime.dispatch import run_action, validate_action
from agent_reach.runtime.result import ReachError, make_item

SATYA = "https://www.linkedin.com/in/satyanadella/"
ANTHROPIC = "https://www.linkedin.com/company/anthropicresearch/"
TWEET_ID = "1886192184808149383"

#: OpenCLI 2.1.0 commands that write or expose private inbox, connection, notification or analytics data.
FORBIDDEN = {
    "linkedin": {"connect", "login", "safe-send", "salesnav-message", "inbox", "connections", "sent-invitations",
                 "thread-snapshot", "salesnav-inbox", "salesnav-thread", "salesnav-search", "post-analytics",
                 "profile-analytics", "jobs-preferences", "whoami"},
    "twitter": {"accept", "block", "bookmark", "delete", "follow", "follow-batch", "hide-reply", "like", "list-add",
                "list-add-batch", "list-create", "list-delete", "list-remove", "list-remove-batch", "login",
                "mute-word", "post", "quote", "reply", "reply-dm", "retweet", "unblock", "unbookmark", "unfollow",
                "unlike", "unretweet", "download", "notifications", "bookmarks", "bookmark-folder",
                "bookmark-folders", "device-follow", "whoami"},
}
#: Action-name words that would mean a write; matched as whole words ("posts" and "followers" read).
WRITE_VERBS = {"post", "like", "follow", "unfollow", "connect", "send", "message", "reply", "join", "add",
               "subscribe", "comment", "share", "delete", "invite", "retweet", "bookmark", "block", "mute", "dm"}


class Recorder:
    """Stands in for opencli_call: records (site, args) and returns canned rows."""

    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def __call__(self, site, args, **kwargs):
        self.calls.append((site, list(args)))
        return self.rows


@pytest.fixture
def li(monkeypatch):
    rec = Recorder([{"name": "Satya Nadella"}])
    monkeypatch.setattr(_opencli_site, "opencli_call", rec)
    return rec


@pytest.fixture
def x(monkeypatch):
    rec = Recorder([{"id": TWEET_ID, "author": "karpathy", "text": "t"}])
    monkeypatch.setattr(twitter, "opencli_call", rec)
    # The OpenCLI adapter route (older OpenCLI without the Page API); page reads are tested separately.
    monkeypatch.setattr(twitter, "opencli_page_api_available", lambda: False)
    return rec


def _run(channel, action, params):
    """Validate like the dispatcher, then call the action's only backend."""
    found, clean = validate_action(channel, action, params)
    return getattr(channel, found.backends[0][1])(timeout=5, **clean)


def _bad_input(channel, action, params):
    with pytest.raises(ReachError) as exc:
        _run(channel, action, params)
    assert exc.value.code == "BAD_INPUT"
    return exc.value


# ── LinkedIn ──

@pytest.mark.parametrize("target", ["satyanadella", "@satyanadella", SATYA, "https://www.linkedin.com/in/satyanadella",
                                    "https://in.linkedin.com/in/satyanadella/?trk=public", "linkedin.com/in/satyanadella"])
def test_linkedin_profile_targets_become_one_canonical_url(target):
    assert profile_url(target) == SATYA


@pytest.mark.parametrize("target", ["anthropicresearch", ANTHROPIC, "https://linkedin.com/company/anthropicresearch",
                                    "https://www.linkedin.com/company/anthropicresearch/about/?viewAsMember=true"])
def test_linkedin_company_targets_become_one_canonical_url(target):
    assert company_url(target) == ANTHROPIC


@pytest.mark.parametrize("action,target", [
    ("profile", "Satya Nadella"),
    ("profile", "https://linkedin.com.evil.test/in/satyanadella/"),
    ("profile", "https://user@linkedin.com/in/satyanadella/"),
    ("profile", "https://www.linkedin.com/in/satyanadella/details/experience/"),
    ("profile", ANTHROPIC),
    ("posts", ANTHROPIC),  # upstream reads posts of people (/in/) only
    ("company", SATYA),
    ("company", "--help"),
])
def test_linkedin_bad_targets_fail_before_any_call(li, action, target):
    _bad_input(LinkedInChannel(), action, {"target": target})
    assert li.calls == []


def test_linkedin_profile_always_names_the_profile_and_reads_sections(li):
    li.rows = [{"profile_url": SATYA, "name": "Satya Nadella", "headline": "Chairman and CEO at Microsoft",
                "location": "Redmond, Washington", "about": "As chairman and CEO of Microsoft...",
                "experience": "Microsoft 34 yrs", "education": "The University of Chicago Booth", "services": ""}]
    [item] = _run(LinkedInChannel(), "profile", {"target": "satyanadella"})
    assert li.calls == [("linkedin", ["profile-read", "--profile-url", SATYA])]
    assert (item["title"], item["url"], item["author"]) == ("Satya Nadella", SATYA, "satyanadella")
    assert item["text"].splitlines()[0] == "Chairman and CEO at Microsoft"
    assert "Experience: Microsoft 34 yrs" in item["text"] and "Education: The University" in item["text"]
    assert "Services" not in item["text"] and item["raw"]["location"] == "Redmond, Washington"


def test_linkedin_posts_keep_engagement_and_relative_age(li):
    li.rows = [{"rank": 1, "author": "Satya Nadella", "posted_at": "3d", "body": "Agents everywhere.",
                "reactions": 5120, "comments": 310, "reposts": 98,
                "url": "https://www.linkedin.com/feed/update/urn:li:activity:1/"}] * 3
    items = _run(LinkedInChannel(), "posts", {"target": SATYA, "limit": 2})
    assert li.calls == [("linkedin", ["posts", "--profile-url", SATYA, "--limit", "2"])]
    assert len(items) == 2
    assert items[0]["text"] == "Agents everywhere." and items[0]["author"] == "Satya Nadella"
    assert items[0]["published_at"] == "3d" and items[0]["raw"]["reactions"] == 5120
    assert items[0]["url"] == "https://www.linkedin.com/feed/update/urn:li:activity:1/"


def test_linkedin_company_summary(li):
    li.rows = [{"name": "Anthropic", "industry": "Research Services", "size": "501-1,000 employees",
                "headquarters": "San Francisco, CA", "founded": "2021", "website": "https://www.anthropic.com",
                "specialties": "", "followers": 1234567, "about": "AI safety and research company.",
                "url": "https://www.linkedin.com/company/anthropicresearch/about/"}]
    [item] = _run(LinkedInChannel(), "company", {"target": "anthropicresearch"})
    assert li.calls == [("linkedin", ["company", ANTHROPIC])]
    assert item["title"] == "Anthropic" and item["url"].endswith("/anthropicresearch/about/")
    assert "Industry: Research Services" in item["text"] and "Followers: 1,234,567" in item["text"]
    assert "About: AI safety" in item["text"] and "Specialties" not in item["text"]


def test_linkedin_people_search_defaults_small_and_warns_about_the_monthly_limit(li):
    li.rows = [{"rank": 1, "name": "Ada Agent", "headline": "Founder, agent startup", "location": "Berlin",
                "profile_url": "https://www.linkedin.com/in/ada-agent/"}]
    action = next(a for a in LinkedInChannel().actions if a.name == "people")
    assert next(p for p in action.params if p.name == "limit").default <= 3
    assert "monthly" in action.help
    [item] = _run(LinkedInChannel(), "people", {"query": "ai agent founder"})
    assert li.calls == [("linkedin", ["people-search", "ai agent founder", "--limit", "3"])]
    assert (item["title"], item["author"]) == ("Ada Agent", "ada-agent")
    assert item["url"] == "https://www.linkedin.com/in/ada-agent/"
    assert item["text"] == "Founder, agent startup\nLocation: Berlin"


@pytest.mark.parametrize("action,params", [("people", {"query": "x", "limit": 11}),
                                           ("posts", {"target": "satyanadella", "limit": 101}),
                                           ("feed", {"limit": 101})])
def test_linkedin_limits_above_upstream_maximum_are_rejected(li, action, params):
    _bad_input(LinkedInChannel(), action, params)
    assert li.calls == []


def test_linkedin_feed_reads_the_home_timeline(li):
    li.rows = [{"rank": 1, "author": "Jane Doe", "author_url": "https://www.linkedin.com/in/jane/",
                "text": "Shipping our agent eval harness today.", "posted_at": "5h", "reactions": 12,
                "comments": 2, "url": "https://www.linkedin.com/feed/update/urn:li:activity:2/"}]
    [item] = _run(LinkedInChannel(), "feed", {})
    assert li.calls == [("linkedin", ["timeline", "--limit", "10"])]
    assert (item["author"], item["published_at"]) == ("Jane Doe", "5h")
    assert item["text"] == "Shipping our agent eval harness today."


@pytest.mark.parametrize("url,covered", [
    (SATYA, True), ("https://www.linkedin.com/in/satyanadella", True), (ANTHROPIC, True),
    ("https://www.linkedin.com/company/anthropicresearch/about/", True),
    ("https://www.linkedin.com/jobs/view/4500511181", True),
    ("https://www.linkedin.com/in/satyanadella/recent-activity/all/", False),
    ("https://www.linkedin.com/company/anthropicresearch/posts/", False),
    ("https://www.linkedin.com/posts/someone_title-activity-7500953346380292096-Dc9P", True),
    ("https://www.linkedin.com/feed/update/urn:li:activity:7500953346380292096/", True),
    ("https://www.linkedin.com/feed/update/urn%3Ali%3AugcPost%3A7500953346380292096/", True),
    ("https://www.linkedin.com/pulse/some-article-abc", False),
    ("https://www.linkedin.com/feed/", False),
    ("satyanadella", False),
])
def test_linkedin_read_covers_jobs_profiles_and_company_pages(url, covered):
    assert LinkedInChannel().reads(url) is covered


@pytest.mark.parametrize("target,command", [
    ("https://in.linkedin.com/in/satyanadella?trk=x", ["profile-read", "--profile-url", SATYA]),
    ("https://www.linkedin.com/company/anthropicresearch/about/", ["company", ANTHROPIC]),
    ("https://www.linkedin.com/jobs/view/ai-engineer-4500511181/", ["job-detail",
                                                                    "https://www.linkedin.com/jobs/view/4500511181"]),
])
def test_linkedin_read_sends_each_link_to_its_reader(li, target, command):
    _run(LinkedInChannel(), "read", {"target": target})
    assert li.calls == [("linkedin", command)]


def test_linkedin_read_of_a_profile_on_an_added_channel_uses_the_site_tool(li, monkeypatch):
    data = state.load()
    data["channels"]["linkedin"] = {"added_at": state.now()}
    state.save(data)
    monkeypatch.setattr(WebChannel, "_jina_read", lambda self, **k: pytest.fail("public page read first"))
    out = run_action(LinkedInChannel(), "read", {"target": "https://www.linkedin.com/in/satyanadella"})
    assert out["ok"] and out["backend"] == "opencli" and out["items"][0]["url"] == SATYA


def test_linkedin_profile_read_without_the_channel_tries_the_checked_public_page_first(li, monkeypatch):
    seen = {}

    def jina(self, **kwargs):
        seen.update(kwargs)
        return [make_item(title="Satya Nadella - Microsoft | LinkedIn", url=kwargs["target"],
                          text="Chairman and CEO at Microsoft. " * 10)]

    monkeypatch.setattr(WebChannel, "_jina_read", jina)
    out = run_action(LinkedInChannel(), "read", {"target": "https://in.linkedin.com/in/satyanadella"})
    assert out["ok"] and out["backend"] == "public-web" and seen["target"] == SATYA
    assert li.calls == []


# ── X / Twitter ──

@pytest.mark.parametrize("target,arg", [
    (TWEET_ID, TWEET_ID),
    (f"https://x.com/karpathy/status/{TWEET_ID}", TWEET_ID),
    (f"https://twitter.com/i/web/status/{TWEET_ID}?s=20", TWEET_ID),
    ("https://x.com/i/article/1891234567890123456", "https://x.com/i/article/1891234567890123456"),
])
def test_twitter_article_accepts_post_ids_and_article_links(x, target, arg):
    x.rows = [{"title": "How we build agents", "author": "karpathy", "content": "# Intro\n\nLong text.",
               "url": f"https://x.com/karpathy/status/{TWEET_ID}"}]
    [item] = _run(TwitterChannel(), "article", {"target": target})
    assert x.calls == [("twitter", ["article", arg])]
    assert (item["title"], item["author"]) == ("How we build agents", "karpathy")
    assert item["text"] == "# Intro\n\nLong text." and item["url"].endswith(TWEET_ID)


@pytest.mark.parametrize("target", ["https://x.com/karpathy", "https://x.com.evil.test/i/article/1", "not-an-id"])
def test_twitter_article_rejects_other_links_before_any_call(x, target):
    _bad_input(TwitterChannel(), "article", {"target": target})
    assert x.calls == []


def test_twitter_trending_topics_link_to_a_search(x):
    x.rows = [{"rank": 1, "topic": "AI Agents", "category": "Technology · Trending"},
              {"rank": 2, "topic": "#OpenSource", "category": "Trending in India"}]
    items = _run(TwitterChannel(), "trending", {"limit": 2})
    assert x.calls == [("twitter", ["trending", "--limit", "2"])]
    assert [i["title"] for i in items] == ["AI Agents", "#OpenSource"]
    assert items[0]["url"] == "https://x.com/search?q=AI%20Agents"
    assert items[1]["url"] == "https://x.com/search?q=%23OpenSource"
    assert items[0]["text"] == "Technology · Trending"


@pytest.mark.parametrize("target", ["1234567890", "https://x.com/i/lists/1234567890",
                                    "https://twitter.com/i/lists/1234567890/members"])
def test_twitter_list_reads_the_list_timeline(x, target):
    x.rows = [{"id": TWEET_ID, "author": "karpathy", "text": "new paper", "created_at": "Sun Feb 02 23:17:15 +0000 2025",
               "url": f"https://x.com/karpathy/status/{TWEET_ID}"}]
    [item] = _run(TwitterChannel(), "list", {"target": target})
    assert x.calls == [("twitter", ["list-tweets", "1234567890", "--limit", "10"])]
    assert (item["author"], item["text"], item["published_at"]) == ("karpathy", "new paper", "2025-02-02T23:17:15Z")


@pytest.mark.parametrize("action", ["followers", "following"])
def test_twitter_follow_graph_names_the_user_and_shapes_accounts(x, action):
    x.rows = [{"screen_name": "simonw", "name": "Simon Willison", "bio": "Creator of Datasette",
               "followers": 120000, "verified": False}]
    [item] = _run(TwitterChannel(), action, {"username": "https://x.com/karpathy"})
    assert x.calls == [("twitter", [action, "karpathy", "--limit", "5"])]
    assert (item["title"], item["author"], item["url"]) == ("Simon Willison", "simonw", "https://x.com/simonw")
    assert "Creator of Datasette" in item["text"]


@pytest.mark.parametrize("action,params", [
    ("followers", {"username": "not a handle"}),
    ("following", {"username": "https://x.com/karpathy/status/1"}),
    ("followers", {"username": "karpathy", "limit": 101}),
    ("trending", {"limit": 51}),
    ("list", {"target": "https://x.com/karpathy/lists"}),
])
def test_twitter_bad_input_fails_before_any_call(x, action, params):
    _bad_input(TwitterChannel(), action, params)
    assert x.calls == []


# ── X search / tweets / thread options ──

SEARCH_ROW = {"id": TWEET_ID, "author": "karpathy", "text": "vibe coding", "created_at": "Sun Feb 02 23:17:15 +0000 2025",
              "likes": 52000, "retweets": 4000, "replies": 1200, "views": 9000000,
              "url": f"https://x.com/i/status/{TWEET_ID}"}


@pytest.mark.parametrize("params,tail", [
    ({}, ["--product", "top"]),
    ({"sort": "latest", "from": "@karpathy", "has": "links", "exclude": "retweets", "top": 3},
     ["--product", "live", "--from", "karpathy", "--has", "links", "--exclude", "retweets",
      "--top-by-engagement", "3"]),
    ({"from": "https://x.com/simonw", "exclude": "replies"}, ["--product", "top", "--from", "simonw",
                                                              "--exclude", "replies"]),
])
def test_twitter_search_maps_options_to_opencli_flags(x, params, tail):
    x.rows = [SEARCH_ROW]
    _run(TwitterChannel(), "search", {"query": "ai agents", **params})
    assert x.calls == [("twitter", ["search", "ai agents", "--limit", "5", *tail])]


def test_twitter_search_passes_raw_x_operators_through_unchanged(x):
    query = '"agent memory" OR rag -crypto lang:en since:2026-01-01 min_faves:100'
    _run(TwitterChannel(), "search", {"query": query, "limit": 3})
    assert x.calls[0][1][:4] == ["search", query, "--limit", "3"]


def test_twitter_search_query_starting_with_an_exclusion_is_not_read_as_a_flag(x):
    _run(TwitterChannel(), "search", {"query": "-crypto ai agents"})
    assert x.calls[0][1][1] == " -crypto ai agents"


@pytest.mark.parametrize("params", [{"sort": "new"}, {"has": "polls"}, {"exclude": "quotes"},
                                    {"from": "not a handle"}, {"top": -1}])
def test_twitter_search_rejects_unknown_options_before_any_call(x, params):
    _bad_input(TwitterChannel(), "search", {"query": "ai agents", **params})
    assert x.calls == []


def test_twitter_search_items_are_shaped_like_read(x):
    x.rows = [SEARCH_ROW]
    [item] = _run(TwitterChannel(), "search", {"query": "vibe coding"})
    assert item["url"] == f"https://x.com/karpathy/status/{TWEET_ID}"
    assert (item["author"], item["text"], item["title"]) == ("karpathy", "vibe coding", None)
    assert item["published_at"] == "2025-02-02T23:17:15Z"
    assert (item["raw"]["likes"], item["raw"]["retweets"], item["raw"]["replies"], item["raw"]["views"]) == (
        52000, 4000, 1200, 9000000)


@pytest.mark.parametrize("params,args", [
    ({}, ["tweets", "karpathy", "--limit", "5", "--page-delay", "1"]),
    ({"limit": 100, "top": 10}, ["tweets", "karpathy", "--limit", "100", "--page-delay", "1",
                                 "--top-by-engagement", "10"]),
])
def test_twitter_tweets_options(x, params, args):
    x.rows = [SEARCH_ROW]
    [item] = _run(TwitterChannel(), "tweets", {"username": "@karpathy", **params})
    assert x.calls == [("twitter", args)]
    assert item["published_at"] == "2025-02-02T23:17:15Z" and item["author"] == "karpathy"


@pytest.mark.parametrize("params,args", [
    ({}, ["thread", TWEET_ID, "--limit", "50"]),
    ({"limit": 20, "top": 5}, ["thread", TWEET_ID, "--limit", "20", "--top-by-engagement", "5"]),
])
def test_twitter_thread_options(x, params, args):
    x.rows = [SEARCH_ROW]
    [item] = _run(TwitterChannel(), "thread", {"target": f"https://x.com/karpathy/status/{TWEET_ID}", **params})
    assert x.calls == [("twitter", args)]
    assert item["url"] == f"https://x.com/karpathy/status/{TWEET_ID}"


def test_twitter_search_options_parse_on_the_command_line(monkeypatch, capsys):
    import json

    from agent_reach.runtime import cli

    seen = {}

    def fake_run_action(channel, action, params, **kwargs):
        seen.update(params)
        return {"ok": True}

    monkeypatch.setattr(cli, "run_action", fake_run_action)
    cli.main(["twitter", "search", "ai", "agents", "--from", "@karpathy", "--sort", "latest", "--top", "3"])
    json.loads(capsys.readouterr().out)
    assert seen["query"] == "ai agents" and seen["from"] == "@karpathy"
    assert (seen["sort"], seen["top"]) == ("latest", "3")


# ── read-only guarantee ──

SAMPLES = {
    "linkedin": {
        "jobs": [{"query": "python"}],
        "read": [{"target": "https://www.linkedin.com/jobs/view/4500511181"}, {"target": SATYA}, {"target": ANTHROPIC}],
        "profile": [{"target": "satyanadella"}], "posts": [{"target": "satyanadella"}],
        "company": [{"target": "anthropicresearch"}], "people": [{"query": "ai agents"}], "feed": [{}],
    },
    "twitter": {
        "search": [{"query": "ai agents"}], "read": [{"target": TWEET_ID}], "profile": [{"username": "karpathy"}],
        "tweets": [{"username": "karpathy"}], "thread": [{"target": TWEET_ID}], "article": [{"target": TWEET_ID}],
        "trending": [{}], "list": [{"target": "123"}], "followers": [{"username": "karpathy"}],
        "following": [{"username": "karpathy"}],
    },
}
MODULES = {"linkedin": linkedin, "twitter": twitter}
CHANNELS = {"linkedin": LinkedInChannel, "twitter": TwitterChannel}


@pytest.mark.parametrize("site", sorted(SAMPLES))
def test_every_action_runs_only_read_commands(monkeypatch, site):
    channel = CHANNELS[site]()
    assert {a.name for a in channel.actions} == set(SAMPLES[site]), "give every action a sample so it is checked"
    rec = Recorder([{"id": TWEET_ID, "author": "karpathy", "text": "t", "screen_name": "karpathy",
                     "name": "Someone", "topic": "AI", "profile_url": SATYA}])
    monkeypatch.setattr(_opencli_site, "opencli_call", rec)
    monkeypatch.setattr(twitter, "opencli_call", rec)
    for action, samples in SAMPLES[site].items():
        assert not set(re.split(r"[-_]", action)) & WRITE_VERBS, action
        for params in samples:
            assert _run(channel, action, params), (action, params)
    used = {args[0] for _site, args in rec.calls}
    assert {s for s, _ in rec.calls} == {site}
    assert used <= MODULES[site].READ_COMMANDS
    assert len(rec.calls) == sum(len(v) for v in SAMPLES[site].values())


@pytest.mark.parametrize("site", sorted(SAMPLES))
def test_read_command_allowlists_exclude_write_and_private_commands(site):
    assert not MODULES[site].READ_COMMANDS & FORBIDDEN[site]


@pytest.mark.parametrize("command", ["connect", "safe-send", "salesnav-message", "inbox", "connections"])
def test_linkedin_runner_refuses_commands_outside_the_allowlist(li, command):
    with pytest.raises(ReachError) as exc:
        LinkedInChannel()._run(command, [], 5)
    assert exc.value.code == "BAD_INPUT" and li.calls == []


@pytest.mark.parametrize("command", ["post", "like", "follow", "reply-dm", "list-add"])
def test_twitter_runner_refuses_commands_outside_the_allowlist(x, command):
    with pytest.raises(ReachError) as exc:
        twitter._x([command, "karpathy"], 5)
    assert exc.value.code == "BAD_INPUT" and x.calls == []
