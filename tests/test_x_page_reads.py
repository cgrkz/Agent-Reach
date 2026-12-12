"""X followers/following/trending read the rendered page (OpenCLI 2.1.0's adapters wait for removed hooks)."""

from unittest.mock import Mock

import pytest

from agent_reach.channels import twitter
from agent_reach.channels.twitter import TwitterChannel
from agent_reach.runtime.dispatch import run_action
from agent_reach.runtime.result import NEED_LOGIN, NOT_FOUND, UPSTREAM_BROKEN, ReachError


def _page(monkeypatch, result):
    calls = []

    def run(site, url, script, *, timeout, login_hint=""):
        calls.append({"site": site, "url": url, "script": script})
        return result

    monkeypatch.setattr(twitter, "opencli_page_api_available", lambda: True)
    monkeypatch.setattr(twitter, "opencli_page_eval", run)
    monkeypatch.setattr(twitter, "opencli_call", Mock(side_effect=AssertionError("adapter must not run")))
    return calls


@pytest.mark.parametrize("command", ["followers", "following"])
def test_account_lists_read_the_page(monkeypatch, command):
    calls = _page(monkeypatch, {"kind": "ok", "rows": [
        {"screen_name": "ylecun", "name": "Yann LeCun", "bio": "Professor at NYU"},
        {"screen_name": "someone", "name": "", "bio": ""},
    ]})
    first, second = getattr(TwitterChannel(), f"_opencli_{command}")(username="@karpathy", limit=5, timeout=30)
    assert calls[0]["url"] == f"https://x.com/karpathy/{command}"
    assert '"karpathy"' in calls[0]["script"] and "__" not in calls[0]["script"].replace("__proto__", "")
    assert first == {"title": "Yann LeCun", "url": "https://x.com/ylecun", "author": "ylecun", "published_at": None,
                     "text": "Yann LeCun (@ylecun)\nProfessor at NYU", "raw": first["raw"]}
    assert second["title"] == "someone" and second["text"] == "someone (@someone)"


def test_account_list_respects_limit(monkeypatch):
    _page(monkeypatch, {"kind": "ok", "rows": [{"screen_name": f"u{i}"} for i in range(9)]})
    assert len(TwitterChannel()._opencli_followers(username="karpathy", limit=3, timeout=30)) == 3


@pytest.mark.parametrize("kind,code", [("missing", NOT_FOUND), ("protected", NOT_FOUND), ("login", NEED_LOGIN)])
def test_account_list_page_states(monkeypatch, kind, code):
    _page(monkeypatch, {"kind": kind})
    with pytest.raises(ReachError) as exc:
        TwitterChannel()._opencli_followers(username="karpathy", limit=3, timeout=30)
    assert exc.value.code == code


def test_empty_page_is_not_reported_as_success(monkeypatch):
    _page(monkeypatch, {"kind": "ok", "rows": []})
    out = run_action(TwitterChannel(), "followers", {"username": "karpathy"}, only_backend="opencli")
    assert out["ok"] is False and out["error"]["code"] == UPSTREAM_BROKEN


def test_trending_reads_trend_links(monkeypatch):
    calls = _page(monkeypatch, {"kind": "ok", "rows": [
        {"topic": "#AIAgents", "query": "#AIAgents", "rank": 1, "context": "Trending in Technology · 12.5K posts"},
        {"topic": "Claude Code", "query": '"Claude Code"', "rank": 2, "context": ""},
    ]})
    first, second = TwitterChannel()._opencli_trending(limit=5, timeout=30)
    assert calls[0]["url"] == "https://x.com/explore/tabs/trending"
    assert first["title"] == "#AIAgents" and first["url"] == "https://x.com/search?q=%23AIAgents"
    assert first["text"] == "Trending in Technology · 12.5K posts"
    assert second["url"] == "https://x.com/search?q=%22Claude%20Code%22" and second["text"] is None


def test_page_scripts_only_look_and_scroll():
    for script in (twitter._ACCOUNTS_JS, twitter._TRENDING_JS):
        for forbidden in (".click(", "fetch(", "XMLHttpRequest", "dispatchEvent", "submit("):
            assert forbidden not in script
