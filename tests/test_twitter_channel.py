"""X links read as one structured post; the public page is only a checked fallback."""

import json
from unittest.mock import Mock

import pytest

from agent_reach.channels import twitter
from agent_reach.channels.twitter import TwitterChannel, _status_id
from agent_reach.channels.web import WebChannel
from agent_reach.runtime import cli, state
from agent_reach.runtime.dispatch import run_action
from agent_reach.runtime.result import ReachError, make_item

ROOT_ID, REPLY_ID = "1886192184808149383", "1886271030005567995"
ROOT_TEXT = "There's a new kind of coding I call \"vibe coding\", where you fully give in to the vibes."
WRONG_USER_URL = f"https://x.com/karpathy/status/{REPLY_ID}"


def _row(tweet_id, author, text, created="Sun Feb 02 23:17:15 +0000 2025"):
    return {"id": tweet_id, "author": author, "text": text, "likes": 1, "created_at": created,
            "url": f"https://x.com/{author}/status/{tweet_id}"}


THREAD = [_row(ROOT_ID, "karpathy", ROOT_TEXT),
          _row(REPLY_ID, "elonmusk", "@karpathy Hmm", "Mon Feb 03 04:30:33 +0000 2025"),
          _row("1886271030005567999", "someone", "@elonmusk @karpathy agreed")]


@pytest.fixture
def added():
    data = state.load()
    data["channels"]["twitter"] = {"added_at": state.now()}
    state.save(data)


@pytest.fixture
def opencli(monkeypatch):
    calls = []

    def call(site, args, **kwargs):
        calls.append((site, list(args)))
        return call.rows

    call.rows = THREAD
    call.calls = calls
    monkeypatch.setattr(twitter, "opencli_call", call)
    return call


@pytest.mark.parametrize("target,expected", [
    (f"https://x.com/karpathy/status/{ROOT_ID}", ROOT_ID),
    (f"https://twitter.com/karpathy/status/{ROOT_ID}?s=20", ROOT_ID),
    (f"https://mobile.twitter.com/karpathy/status/{ROOT_ID}/photo/1", ROOT_ID),
    (f"https://x.com/i/web/status/{ROOT_ID}", ROOT_ID),
    (ROOT_ID, ROOT_ID),
    ("https://x.com/karpathy", None),
    ("https://x.com/search?q=vibe", None),
    (f"https://x.com.evil.test/karpathy/status/{ROOT_ID}", None),
])
def test_status_id(target, expected):
    assert _status_id(target) == expected


def test_read_returns_the_requested_post_not_the_conversation_root(added, opencli):
    out = run_action(TwitterChannel(), "read", {"target": WRONG_USER_URL})
    assert out["ok"] and out["backend"] == "opencli"
    assert opencli.calls == [("twitter", ["thread", REPLY_ID, "--limit", "50"])]
    [item] = out["items"]
    assert item["author"] == "elonmusk"
    assert item["url"] == f"https://x.com/elonmusk/status/{REPLY_ID}"
    assert item["text"] == "@karpathy Hmm"
    assert item["published_at"] == "2025-02-03T04:30:33Z"
    assert item["raw"]["id"] == REPLY_ID


def test_read_of_a_root_post(added, opencli):
    out = run_action(TwitterChannel(), "read", {"target": f"https://x.com/karpathy/status/{ROOT_ID}"})
    assert out["items"][0]["author"] == "karpathy" and out["items"][0]["text"] == ROOT_TEXT


X_NOT_FOUND_PAGE = ("[](https://x.com/)\n\n## Post\n\n[Log in](https://x.com/login)[Sign up](https://x.com/signup)\n\n"
                    "## We're unable to show this content\n\nHmm...this page doesn’t exist. Try searching for something else.")
X_POST_PAGE = ("## Post\n\n[Log in](https://x.com/login)[Sign up](https://x.com/signup)\n\n"
               "# Elon Musk on X: \"@karpathy Hmm\"\n\n## Conversation\n\n*   " + ROOT_TEXT
               + "\n*   Hmm\n*   [Log in](https://x.com/login) to see more")


@pytest.mark.parametrize("rows", [[], [THREAD[0]]])
def test_missing_post_is_not_found_when_the_public_page_says_so(added, opencli, monkeypatch, rows):
    opencli.rows = rows
    monkeypatch.setattr(WebChannel, "_jina_read", lambda self, **k: [make_item(
        title="Post Not Found - X | 404 Error", url=k["target"], text=X_NOT_FOUND_PAGE)])
    out = run_action(TwitterChannel(), "read", {"target": f"https://x.com/karpathy/status/{REPLY_ID}"})
    assert not out["ok"] and out["error"]["code"] == "NOT_FOUND" and out["items"] == []
    # "No such post" is not a broken tool: the next read still goes to OpenCLI first.
    assert "opencli" not in state.load().get("backend_health", {}).get("twitter", {}).get("read", {})


def test_public_fallback_is_shaped_into_one_post(added, monkeypatch):
    monkeypatch.setattr(TwitterChannel, "_opencli_read", Mock(side_effect=ReachError("UPSTREAM_BROKEN", "HTML not JSON")))
    monkeypatch.setattr(WebChannel, "_jina_read", lambda self, **k: [make_item(
        title="Elon Musk (@elonmusk) on X", url=k["target"], published_at="2025-02-03T04:30:33.000Z", text=X_POST_PAGE)])
    out = run_action(TwitterChannel(), "read", {"target": WRONG_USER_URL})
    assert out["ok"] and out["backend"] == "public-web"
    [item] = out["items"]
    assert (item["author"], item["text"]) == ("elonmusk", "@karpathy Hmm")
    assert item["url"] == f"https://x.com/elonmusk/status/{REPLY_ID}"
    assert item["published_at"] == "2025-02-03T04:30:33.000Z"
    assert "Log in" not in item["text"]


@pytest.mark.parametrize("title,text", [
    ("X", "[Log in](https://x.com/login)[Sign up](https://x.com/signup)\n\n" + "See what's happening. " * 60),
    ("Elon Musk (@elonmusk) on X", "## Post\n\nNo heading with the post text here. " * 30),
])
def test_public_pages_that_are_not_one_post_are_rejected(added, monkeypatch, title, text):
    monkeypatch.setattr(TwitterChannel, "_opencli_read", Mock(side_effect=ReachError("TIMEOUT", "slow")))
    monkeypatch.setattr(WebChannel, "_jina_read", lambda self, **k: [make_item(title=title, url=k["target"], text=text)])
    out = run_action(TwitterChannel(), "read", {"target": WRONG_USER_URL})
    assert not out["ok"] and out["items"] == []


def test_read_rejects_links_that_are_not_posts_before_any_access(opencli):
    out = run_action(TwitterChannel(), "read", {"target": "https://x.com/karpathy"})
    assert out["error"]["code"] == "BAD_INPUT"
    assert opencli.calls == []


def _read_cli(capsys, argv, monkeypatch):
    seen = {}

    def fake_run_action(channel, action, params, **kwargs):
        seen.update(channel=channel.name, backend=kwargs.get("only_backend"))
        return {"ok": True, "channel": channel.name}

    monkeypatch.setattr(cli, "run_action", fake_run_action)
    cli.main(["read", *argv])
    json.loads(capsys.readouterr().out)
    return seen


@pytest.mark.parametrize("argv,channel", [
    ([WRONG_USER_URL], "twitter"),
    ([f"https://twitter.com/karpathy/status/{ROOT_ID}"], "twitter"),
    (["https://x.com/karpathy"], "web"),
    ([WRONG_USER_URL, "--backend", "jina"], "web"),
    (["https://www.linkedin.com/jobs/view/senior-ai-agent-engineer-12%2B-years-at-yochana-4500511181"], "linkedin"),
    (["https://www.linkedin.com/posts/someone_title-activity-7500953346380292096-Dc9P"], "linkedin"),
    (["https://www.linkedin.com/feed/update/urn:li:activity:7500953346380292096/"], "linkedin"),
    (["https://www.linkedin.com/pulse/we-have-30-ai-agents-production-jason-m-lemkin-lmc5c"], "web"),
    (["https://www.linkedin.com/in/satyanadella/"], "linkedin"),
    (["https://www.linkedin.com/company/anthropicresearch/"], "linkedin"),
    (["https://www.linkedin.com/in/satyanadella/recent-activity/all/"], "web"),
    (["https://www.linkedin.com/company/anthropicresearch/posts/"], "web"),
    (["https://www.reddit.com/r/python/comments/abc/t/", "--backend", "jina"], "web"),
])
def test_read_url_picks_the_channel_whose_read_covers_the_link(capsys, monkeypatch, argv, channel):
    assert _read_cli(capsys, argv, monkeypatch)["channel"] == channel


def test_profile_fills_url_author_and_a_readable_summary(monkeypatch):
    monkeypatch.setattr(twitter, "opencli_call", lambda site, args, **k: [{
        "screen_name": "karpathy", "name": "Andrej Karpathy", "bio": "", "location": "Earth", "url": "",
        "followers": 4520777, "following": 1151, "tweets": 10177, "likes": 26146, "verified": True,
        "created_at": "Tue Apr 21 06:49:15 +0000 2009"}])
    [item] = TwitterChannel()._opencli_profile(username="@karpathy", timeout=5)
    assert item["url"] == "https://x.com/karpathy"
    assert item["author"] == "karpathy" and item["title"] == "Andrej Karpathy"
    assert item["text"].splitlines()[0] == "Andrej Karpathy (@karpathy) · verified"
    assert "Location: Earth" in item["text"] and "Followers: 4,520,777" in item["text"]
    assert "Posts: 10,177" in item["text"] and "Website" not in item["text"]
    assert item["raw"]["followers"] == 4520777


def test_profile_keeps_bio_and_website_in_the_summary(monkeypatch):
    monkeypatch.setattr(twitter, "opencli_call", lambda site, args, **k: [{
        "screen_name": "AnthropicAI", "name": "Anthropic", "bio": "We're an AI safety and research company.",
        "url": "https://anthropic.com", "followers": 2098333, "following": 2, "tweets": 1782, "verified": True}])
    [item] = TwitterChannel()._opencli_profile(username="AnthropicAI", timeout=5)
    assert item["url"] == "https://x.com/AnthropicAI"
    assert "We're an AI safety and research company." in item["text"]
    assert "Website: https://anthropic.com" in item["text"]
