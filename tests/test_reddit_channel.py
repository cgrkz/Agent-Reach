# -*- coding: utf-8 -*-
"""Dedicated tests for Reddit's read-only multi-backend health check."""

from unittest.mock import Mock

import pytest

from agent_reach.channels.reddit import RedditChannel


def test_can_handle_matches_reddit_hosts():
    channel = RedditChannel()
    for url in [
        "https://reddit.com/r/python",
        "https://www.reddit.com/r/python/comments/abc/title/",
        "https://old.reddit.com/r/python",
        "https://redd.it/abc123",
        "HTTPS://REDDIT.COM/r/Python",
    ]:
        assert channel.can_handle(url) is True, url


def test_can_handle_rejects_non_reddit():
    channel = RedditChannel()
    for url in ["https://example.com/r/python", "https://twitter.com/u", ""]:
        assert channel.can_handle(url) is False, url


def test_unconfigured_browser_is_prepared_without_assuming_login(monkeypatch):
    from agent_reach.runtime import browser, session_reuse
    launch = Mock()
    monkeypatch.setattr(browser, "ensure_running", launch)
    monkeypatch.setattr(browser, "connected_contexts", lambda: [])
    monkeypatch.setattr(browser, "bound_context", lambda: None)
    result = session_reuse.prepare("reddit")
    assert launch.call_count == 1 and result["copied_cookies"] == 0
    assert "required_action" not in result and not result.get("blocked")


def test_actual_login_error_is_reported_as_need_login(monkeypatch):
    from agent_reach.channels import reddit
    from agent_reach.runtime.dispatch import run_action
    from agent_reach.runtime.result import NEED_LOGIN, ReachError
    request = Mock(side_effect=ReachError(NEED_LOGIN, "Login wall on the selected browser path"))
    monkeypatch.setattr(reddit, "opencli_page_api_available", lambda: False)
    monkeypatch.setattr(reddit, "opencli_call", request)
    result = run_action(RedditChannel(), "search", {"query": "DeepSeek"}, only_backend="opencli")
    assert request.call_count == 1
    assert result["error"]["code"] == NEED_LOGIN


def test_bare_403_is_not_classified_as_login():
    from agent_reach.backends.opencli import _opencli_error
    assert _opencli_error("HTTP 403 Forbidden", "").code != "NEED_LOGIN"


@pytest.mark.parametrize("backend,expected", [(None, "reddit"), ("jina", "web"), ("opencli", "reddit")])
def test_read_url_defaults_to_public_web_and_preserves_explicit_browser(monkeypatch, capsys, backend, expected):
    import json

    from agent_reach.runtime import cli
    def run(ch, action, params, **kwargs):
        return {"ok": True, "channel": ch.name, "items": [], "error": None}
    monkeypatch.setattr(cli, "run_action", run)
    argv = ["read", "https://www.reddit.com/r/DeepSeek/comments/test/"]
    if backend:
        argv += ["--backend", backend]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["channel"] == expected


# ── Reddit-native search through the logged-in browser page ──


def _page(monkeypatch, result):
    """Route the channel through a fake page script run; returns the recorded calls."""
    from agent_reach.channels import reddit
    calls = []

    def run(site, url, script, *, timeout, login_hint="", mode="fresh"):
        calls.append({"site": site, "url": url, "script": script, "mode": mode})
        return result(url) if callable(result) else result

    monkeypatch.setattr(reddit, "opencli_page_api_available", lambda: True)
    monkeypatch.setattr(reddit, "opencli_page_eval", run)
    monkeypatch.setattr(reddit, "opencli_call", Mock(side_effect=AssertionError("adapter must not run")))
    return calls


def _card(i, **extra):
    row = {"id": f"p{i}", "title": f"Post {i}", "subreddit": "ClaudeAI", "author": f"user{i}",
           "url": f"https://www.reddit.com/r/ClaudeAI/comments/p{i}/post_{i}/",
           "created": "2026-12-12T07:43:15.771000+0000", "score": 10 * i, "comments": i,
           "snippet": "", "snippet_id": "", "nsfw": False, "spoiler": False}
    row.update(extra)
    return row


def test_search_reads_reddit_search_page_not_by_id(monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    calls = _page(monkeypatch, {"kind": "ok", "rows": [_card(1, snippet="matching body", snippet_id="t3_p1"),
                                                       _card(2, snippet="a reply", snippet_id="t1_c2"), _card(3)]})
    items = RedditChannel()._opencli_search(query="claude code", limit=2, timeout=30, sort="new", time="week")
    assert len(calls) == 1 and calls[0]["site"] == "reddit"
    url = urlsplit(calls[0]["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "www.reddit.com", "/search/")
    assert parse_qs(url.query) == {"q": ["claude code"], "type": ["posts"], "sort": ["new"], "t": ["week"]}
    assert "by_id" not in calls[0]["script"] and ".json" not in calls[0]["script"]
    assert [i["title"] for i in items] == ["Post 1", "Post 2"]
    first = items[0]
    assert first["url"] == "https://www.reddit.com/r/ClaudeAI/comments/p1/post_1/"
    assert first["author"] == "user1" and first["published_at"] == "2026-12-12T07:43:15Z"
    assert first["raw"]["score"] == 10 and first["raw"]["num_comments"] == 1
    assert first["text"] == "r/ClaudeAI · u/user1 · 10 points · 1 comments\n\nmatching body"
    assert items[1]["text"].endswith("Matching comment: a reply")


def test_search_in_one_subreddit_restricts_the_search_page(monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    calls = _page(monkeypatch, {"kind": "ok", "rows": [_card(1)]})
    RedditChannel()._opencli_search(query="mcp", limit=5, timeout=30, subreddit="ClaudeAI")
    url = urlsplit(calls[0]["url"])
    assert url.path == "/r/ClaudeAI/search/"
    assert parse_qs(url.query)["restrict_sr"] == ["1"]


@pytest.mark.parametrize("result,code", [
    ({"kind": "ok", "rows": [], "empty": True}, "NOT_FOUND"),
    ({"kind": "ok", "rows": []}, "UPSTREAM_BROKEN"),
    ({"kind": "malformed", "detail": "the search page showed no result cards"}, "UPSTREAM_BROKEN"),
    ({"kind": "blocked"}, "UPSTREAM_BROKEN"),
    ({"kind": "rate-limited"}, "RATE_LIMITED"),
    ({"kind": "login"}, "NEED_LOGIN"),
    ({"kind": "challenge"}, "PLATFORM_BLOCKED"),
    (None, "UPSTREAM_BROKEN"),
])
def test_search_page_failures_map_to_reach_codes(monkeypatch, result, code):
    from agent_reach.runtime.result import ReachError
    _page(monkeypatch, result)
    with pytest.raises(ReachError) as err:
        RedditChannel()._opencli_search(query="x", limit=5, timeout=30)
    assert err.value.code == code
    if result and result["kind"] == "blocked":
        assert "network-security" in err.value.hint


def test_blocked_site_search_still_falls_back_to_public_web(monkeypatch):
    """Site search runs first for an added channel; only its failure reaches public web."""
    from agent_reach.channels.web import WebChannel
    from agent_reach.runtime import state
    from agent_reach.runtime.dispatch import run_action
    from agent_reach.runtime.result import make_item
    data = state.load()
    data["channels"]["reddit"] = {"added_at": state.now()}
    state.save(data)
    calls = _page(monkeypatch, {"kind": "blocked"})
    monkeypatch.setattr(WebChannel, "_exa_search", Mock(return_value=[make_item(
        title="t", url="https://www.reddit.com/r/python/comments/abc/t", text="A public reddit thread body.")]))
    out = run_action(RedditChannel(), "search", {"query": "claude code", "limit": 2})
    # The warm tab tries first; a block there gets one real page load before giving up.
    assert [c["mode"] for c in calls] == ["reuse", "load"]
    assert out["ok"] and out["backend"] == "public-web"
    assert out["meta"]["attempts"][0]["backend"] == "opencli"


@pytest.mark.parametrize("params", [{"sort": "best"}, {"time": "decade"}, {"subreddit": "r/no spaces"}])
def test_search_rejects_unknown_sort_time_or_subreddit_before_any_request(monkeypatch, params):
    from agent_reach.runtime.dispatch import run_action
    calls = _page(monkeypatch, {"kind": "ok", "rows": [_card(1)]})
    out = run_action(RedditChannel(), "search", {"query": "x", **params}, only_backend="opencli")
    assert out["error"]["code"] == "BAD_INPUT" and calls == []


def test_search_sort_and_time_are_case_insensitive(monkeypatch):
    from agent_reach.runtime.dispatch import run_action
    calls = _page(monkeypatch, {"kind": "ok", "rows": [_card(1)]})
    out = run_action(RedditChannel(), "search", {"query": "x", "sort": "TOP", "time": "Day"}, only_backend="opencli")
    assert out["ok"], out
    assert "sort=top" in calls[0]["url"] and "t=day" in calls[0]["url"]


def test_search_without_page_api_uses_the_opencli_adapter_with_sort_and_time(monkeypatch):
    from agent_reach.channels import reddit
    monkeypatch.setattr(reddit, "opencli_page_api_available", lambda: False)
    call = Mock(return_value={"ok": True, "data": [{
        "id": "p1", "title": "T", "subreddit": "r/python", "author": "a", "score": 7, "comments": 3,
        "url": "https://www.reddit.com/r/python/comments/p1/t/", "created_utc": 1797033373, "selftext": "body"}]})
    monkeypatch.setattr(reddit, "opencli_call", call)
    items = RedditChannel()._opencli_search(query="q", limit=5, timeout=30, sort="new", time="day", subreddit="python")
    assert call.call_args.args[1] == ["search", "q", "--limit", "5", "--sort", "new", "--time", "day",
                                      "--subreddit", "python"]
    assert items[0]["published_at"] == "2026-12-11T23:56:13Z"
    assert items[0]["text"] == "r/python · u/a · 7 points · 3 comments\n\nbody"


# ── read: post metadata and more comments ──


def _thread(n_top=3, replies=2, num_comments=None):
    comments = []
    for i in range(n_top):
        comments.append({"id": f"c{i}", "depth": 0, "author": f"top{i}", "score": 100 - i, "body": f"top {i}"})
        for j in range(replies):
            comments.append({"id": f"c{i}r{j}", "depth": 1, "author": f"rep{i}{j}", "score": None,
                             "body": f"reply {i}.{j}\nsecond line"})
    total = len(comments) if num_comments is None else num_comments
    post = {"id": "1yiq35d", "title": "GPT 6.3 Astra", "author": "Eyelbee", "subreddit": "r/ClaudeAI",
            "score": 680, "upvote_ratio": 0.8, "num_comments": total, "created_utc": 1797033373,
            "permalink": "/r/ClaudeAI/comments/1yiq35d/gpt_63_astra/", "selftext": "post body",
            "link_url": "https://i.redd.it/x.jpeg", "post_hint": "image"}
    return {"kind": "ok", "post": post, "comments": comments, "hidden": 0}


def test_read_fills_post_fields_and_comment_count(monkeypatch):
    calls = _page(monkeypatch, _thread())
    item, = RedditChannel()._opencli_read(target="https://www.reddit.com/r/ClaudeAI/comments/1yiq35d/x/",
                                          timeout=30)
    assert calls[0]["url"] == "https://www.reddit.com/comments/1yiq35d/"
    assert item["title"] == "GPT 6.3 Astra"
    assert item["url"] == "https://www.reddit.com/r/ClaudeAI/comments/1yiq35d/gpt_63_astra/"
    assert item["author"] == "Eyelbee" and item["published_at"] == "2026-12-11T23:56:13Z"
    raw = item["raw"]
    assert (raw["score"], raw["num_comments"], raw["comments_shown"], raw["comment_sort"]) == (680, 9, 9, "best")
    assert item["text"].startswith("GPT 6.3 Astra\n\nr/ClaudeAI · u/Eyelbee · 680 points · 9 comments\n\npost body"
                                   "\n\nhttps://i.redd.it/x.jpeg\n\n--- 9 of 9 comments, sorted by best ---")
    assert "@top0 (100 points): top 0" in item["text"]
    assert "\n  @rep00: reply 0.0\n    second line" in item["text"]
    assert "comments not shown" not in item["text"]
    script = calls[0]["script"]
    # Same endpoint as OpenCLI's read; API limit is 3 x the 50-comment default.
    assert 'POST_ID = "1yiq35d"' in script and 'SORT = "best"' in script and "LIMIT = 150" in script
    assert "/comments/' + POST_ID + '.json" in script


def test_read_comment_budget_sets_api_limit_and_sort(monkeypatch):
    calls = _page(monkeypatch, _thread())
    RedditChannel()._opencli_read(target="1yiq35d", timeout=30, comments=200, sort="new")
    assert "LIMIT = 500" in calls[0]["script"] and 'SORT = "new"' in calls[0]["script"]
    RedditChannel()._opencli_read(target="1yiq35d", timeout=30, comments=10)
    assert "LIMIT = 100" in calls[1]["script"]


def test_read_caps_comments_mixing_threads_and_replies_and_says_what_is_missing(monkeypatch):
    _page(monkeypatch, _thread(n_top=4, replies=3, num_comments=20))
    item, = RedditChannel()._opencli_read(target="1yiq35d", timeout=30, comments=6)
    shown = item["raw"]["comments"]
    # The best threads come with their best replies; parents always kept, thread order kept.
    assert [c["id"] for c in shown] == ["c0", "c0r0", "c0r1", "c1", "c1r0", "c2"]
    assert item["raw"]["comments_loaded"] == 16
    assert "--- 6 of 20 comments" in item["text"]
    assert item["text"].endswith("[comments not shown: 10 cut by --comments 6 (max 200); "
                                 "4 not returned by Reddit (deleted, removed or nested deeper)]")


def test_pick_comments_keeps_every_parent():
    from agent_reach.channels.reddit import pick_comments
    rows = [{"id": "a", "depth": 0}, {"id": "a1", "depth": 1}, {"id": "a11", "depth": 2},
            {"id": "b", "depth": 0}, {"id": "b1", "depth": 1}]
    assert [c["id"] for c in pick_comments(rows, 3)] == ["a", "a1", "b"]
    assert [c["id"] for c in pick_comments(rows, 4)] == ["a", "a1", "b", "b1"]
    assert pick_comments(rows, 0) == []


@pytest.mark.parametrize("target,expected", [
    ("1yiq35d", ("1yiq35d", "https://www.reddit.com/comments/1yiq35d/")),
    ("t3_1YIQ35D", ("1yiq35d", "https://www.reddit.com/comments/1yiq35d/")),
    ("https://redd.it/1yiq35d", ("1yiq35d", "https://www.reddit.com/comments/1yiq35d/")),
    ("https://old.reddit.com/r/x/comments/1yiq35d/slug/c0mment/", ("1yiq35d", "https://www.reddit.com/comments/1yiq35d/")),
    ("www.reddit.com/r/ClaudeAI/comments/1yiq35d/", ("1yiq35d", "https://www.reddit.com/comments/1yiq35d/")),
    ("https://www.reddit.com/r/ClaudeAI/s/AbC12xyZ", (None, "https://www.reddit.com/r/ClaudeAI/s/AbC12xyZ/")),
])
def test_read_target_accepts_post_links_ids_and_share_links(target, expected):
    from agent_reach.channels.reddit import read_target
    assert read_target(target) == expected


@pytest.mark.parametrize("target", [
    "https://example.com/r/x/comments/abc12/", "https://www.reddit.com/r/python/",
    "https://www.reddit.com/r/x/comments/", "https://evil.example/https://www.reddit.com/comments/abc12/",
    "not a link", "https://notreddit.com/comments/abc12/",
])
def test_read_target_rejects_non_post_links(target):
    from agent_reach.channels.reddit import read_target
    from agent_reach.runtime.result import ReachError
    with pytest.raises(ReachError) as err:
        read_target(target)
    assert err.value.code == "BAD_INPUT"


def test_share_link_lets_the_page_find_the_post_id(monkeypatch):
    calls = _page(monkeypatch, _thread())
    RedditChannel()._opencli_read(target="https://www.reddit.com/r/ClaudeAI/s/AbC12xyZ", timeout=30)
    assert calls[0]["url"] == "https://www.reddit.com/r/ClaudeAI/s/AbC12xyZ/"
    assert "POST_ID = null" in calls[0]["script"]


@pytest.mark.parametrize("result,code", [
    ({"kind": "http", "status": 404, "reason": ""}, "NOT_FOUND"),
    ({"kind": "http", "status": 403, "reason": "private"}, "NOT_FOUND"),
    ({"kind": "http", "status": 500}, "UPSTREAM_BROKEN"),
    ({"kind": "blocked", "status": 403}, "UPSTREAM_BROKEN"),
    ({"kind": "rate-limited", "status": 429}, "RATE_LIMITED"),
    ({"kind": "html", "status": 403, "preview": "<html>Log In to Reddit"}, "NEED_LOGIN"),
    ({"kind": "html", "status": 200, "preview": "<html>"}, "UPSTREAM_BROKEN"),
    ({"kind": "not-post", "path": "/r/python/"}, "UPSTREAM_BROKEN"),
])
def test_read_failures_map_to_reach_codes(monkeypatch, result, code):
    from agent_reach.runtime.result import ReachError
    _page(monkeypatch, result)
    with pytest.raises(ReachError) as err:
        RedditChannel()._opencli_read(target="1yiq35d", timeout=30)
    assert err.value.code == code


def test_missing_post_is_final_and_never_shows_public_web_text(monkeypatch):
    from agent_reach.channels.web import WebChannel
    from agent_reach.runtime import state
    from agent_reach.runtime.dispatch import run_action
    data = state.load()
    data["channels"]["reddit"] = {"added_at": state.now()}
    state.save(data)
    _page(monkeypatch, {"kind": "http", "status": 404, "reason": ""})
    jina = Mock()
    monkeypatch.setattr(WebChannel, "_jina_read", jina)
    out = run_action(RedditChannel(), "read", {"target": "https://www.reddit.com/r/ClaudeAI/comments/zzzzzz9/x/"})
    assert out["error"]["code"] == "NOT_FOUND"
    jina.assert_not_called()


@pytest.mark.parametrize("params", [{"comments": 0}, {"comments": 201}, {"sort": "hot"}])
def test_read_rejects_bad_comment_options_before_any_request(monkeypatch, params):
    from agent_reach.runtime.dispatch import run_action
    calls = _page(monkeypatch, _thread())
    out = run_action(RedditChannel(), "read", {"target": "1yiq35d", **params}, only_backend="opencli")
    assert out["error"]["code"] == "BAD_INPUT" and calls == []


def test_read_cli_flags_reach_the_backend(monkeypatch, capsys):
    import json

    from agent_reach.runtime import cli
    calls = _page(monkeypatch, _thread())
    assert cli.main(["reddit", "read", "1yiq35d", "--comments", "200", "--sort", "top",
                     "--backend", "opencli"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["items"][0]["raw"]["comment_sort"] == "top"
    assert "LIMIT = 500" in calls[0]["script"]


def test_read_without_page_api_uses_the_opencli_adapter(monkeypatch):
    from agent_reach.channels import reddit
    monkeypatch.setattr(reddit, "opencli_page_api_available", lambda: False)
    call = Mock(return_value={"ok": True, "data": [
        {"type": "POST", "author": "op", "score": 5, "text": "Title here\n\nBody text"},
        {"type": "L0", "author": "a", "score": 3, "text": "first"},
        {"type": "L1", "author": "b", "score": 1, "text": "  > reply\n  > more"},
        {"type": "L2", "author": "", "score": "", "text": "    [+2 more replies]"},
        {"type": "", "author": "", "score": "", "text": "[+4 more top-level comments]"},
    ]})
    monkeypatch.setattr(reddit, "opencli_call", call)
    item, = RedditChannel()._opencli_read(target="https://www.reddit.com/r/x/comments/abc12/t/", timeout=30,
                                          comments=80, sort="top")
    assert call.call_args.args[1] == ["read", "abc12", "--sort", "top", "--limit", "80", "--depth", "3",
                                      "--replies", "10"]
    assert item["title"] == "Title here" and item["url"] == "https://www.reddit.com/comments/abc12/"
    assert item["raw"]["score"] == 5 and item["raw"]["comments_shown"] == 2
    assert "@a (3 points): first" in item["text"] and "\n  @b (1 points): reply\n    more" in item["text"]


# ── subreddit ──


def test_subreddit_fills_text_score_and_comment_count(monkeypatch):
    from agent_reach.channels import reddit
    monkeypatch.setattr(reddit, "opencli_page_api_available", lambda: False)
    call = Mock(return_value={"ok": True, "data": [
        {"id": "a", "title": "Text post", "subreddit": "r/ClaudeAI", "author": "x", "upvotes": 113, "comments": 31,
         "url": "https://www.reddit.com/r/ClaudeAI/comments/a/t/", "created_utc": 1797033373,
         "selftext": "Back in August...", "post_hint": "text", "url_overridden_by_dest": ""},
        {"id": "b", "title": "Image post", "subreddit": "r/ClaudeAI", "author": "y", "upvotes": 9, "comments": 2,
         "url": "https://www.reddit.com/r/ClaudeAI/comments/b/t/", "created_utc": 1797033373,
         "selftext": "", "post_hint": "image", "url_overridden_by_dest": "https://i.redd.it/b.png"},
    ]})
    monkeypatch.setattr(reddit, "opencli_call", call)
    text_post, image_post = RedditChannel()._opencli_subreddit(name="r/ClaudeAI", limit=5, timeout=30, sort="new")
    assert call.call_args.args[1] == ["subreddit", "ClaudeAI", "--sort", "new", "--limit", "5"]
    assert text_post["text"] == "r/ClaudeAI · u/x · 113 points · 31 comments\n\nBack in August..."
    assert (text_post["raw"]["score"], text_post["raw"]["num_comments"]) == (113, 31)
    assert image_post["text"].endswith("\n\nhttps://i.redd.it/b.png")


def test_subreddit_top_passes_time_window(monkeypatch):
    from agent_reach.channels import reddit
    monkeypatch.setattr(reddit, "opencli_page_api_available", lambda: False)
    call = Mock(return_value={"ok": True, "data": [{"id": "a", "title": "t", "url": "u"}]})
    monkeypatch.setattr(reddit, "opencli_call", call)
    RedditChannel()._opencli_subreddit(name="python", limit=3, timeout=30, sort="top", time="week")
    assert call.call_args.args[1][-2:] == ["--time", "week"]


def test_subreddit_reads_the_community_page_not_the_blocked_listing(monkeypatch):
    calls = _page(monkeypatch, {"kind": "ok", "rows": [
        {"id": "a", "title": "Text post", "subreddit": "ClaudeAI", "author": "x", "score": 113, "num_comments": 31,
         "url": "https://www.reddit.com/r/ClaudeAI/comments/a/t/", "created": "2026-12-12T02:34:04.260000+0000",
         "selftext": "Back in August...", "link_url": ""},
        {"id": "b", "title": "Link post", "subreddit": "ClaudeAI", "author": "y", "score": 9, "num_comments": 2,
         "url": "https://www.reddit.com/r/ClaudeAI/comments/b/t/", "created_utc": 1797033373,
         "selftext": "", "link_url": "https://example.com/x"},
    ]})
    text_post, link_post = RedditChannel()._opencli_subreddit(name="r/ClaudeAI", limit=5, timeout=30, sort="new")
    assert calls[0]["url"] == "https://www.reddit.com/r/ClaudeAI/new/"
    assert '"ClaudeAI"' in calls[0]["script"] and '"new"' in calls[0]["script"]
    assert text_post["text"] == "r/ClaudeAI · u/x · 113 points · 31 comments\n\nBack in August..."
    assert text_post["published_at"] == "2026-12-12T02:34:04Z"
    assert (text_post["raw"]["score"], text_post["raw"]["num_comments"]) == (113, 31)
    assert link_post["text"].endswith("\n\nhttps://example.com/x")


@pytest.mark.parametrize("sort,time,url", [
    ("hot", "all", "https://www.reddit.com/r/python/"),
    ("top", "week", "https://www.reddit.com/r/python/top/?t=week"),
    ("controversial", "day", "https://www.reddit.com/r/python/controversial/?t=day"),
    ("rising", "week", "https://www.reddit.com/r/python/rising/"),
])
def test_subreddit_page_url_per_sort(monkeypatch, sort, time, url):
    calls = _page(monkeypatch, {"kind": "ok", "rows": [{"id": "a", "title": "t", "url": "u"}]})
    RedditChannel()._opencli_subreddit(name="python", limit=3, timeout=30, sort=sort, time=time)
    assert calls[0]["url"] == url


def test_missing_subreddit_is_not_found_and_final(monkeypatch):
    from agent_reach.runtime.dispatch import run_action
    _page(monkeypatch, {"kind": "no-subreddit"})
    out = run_action(RedditChannel(), "subreddit", {"name": "zzznosuchsub918273"}, only_backend="opencli")
    assert out["error"]["code"] == "NOT_FOUND"
    assert "r/zzznosuchsub918273 was not found" in out["error"]["message"]


def test_empty_subreddit_listing_is_not_found(monkeypatch):
    from agent_reach.runtime.result import NOT_FOUND, ReachError
    _page(monkeypatch, {"kind": "ok", "rows": [], "empty": True})
    with pytest.raises(ReachError) as exc:
        RedditChannel()._opencli_subreddit(name="python", limit=3, timeout=30, sort="rising")
    assert exc.value.code == NOT_FOUND


def test_blocked_subreddit_page_is_upstream_broken(monkeypatch):
    from agent_reach.runtime.result import UPSTREAM_BROKEN, ReachError
    _page(monkeypatch, {"kind": "blocked"})
    with pytest.raises(ReachError) as exc:
        RedditChannel()._opencli_subreddit(name="python", limit=3, timeout=30)
    assert exc.value.code == UPSTREAM_BROKEN


@pytest.mark.parametrize("params", [{"sort": "best"}, {"time": "forever"}, {"name": "bad name!"}])
def test_subreddit_rejects_bad_options(monkeypatch, params):
    from agent_reach.channels import reddit
    from agent_reach.runtime.dispatch import run_action
    call = Mock()
    monkeypatch.setattr(reddit, "opencli_call", call)
    out = run_action(RedditChannel(), "subreddit", {"name": "python", **params}, only_backend="opencli")
    assert out["error"]["code"] == "BAD_INPUT"
    call.assert_not_called()


@pytest.mark.parametrize("value,expected", [
    ("2026-12-12T07:43:15.771000+0000", "2026-12-12T07:43:15Z"),
    ("2026-12-07T13:31:51.997Z", "2026-12-07T13:31:51Z"),
    ("2026-12-07T19:01:51+05:30", "2026-12-07T13:31:51Z"),
    (1797033373, "2026-12-11T23:56:13Z"),
    ("", None), ("5d ago", None), (None, None),
])
def test_page_timestamps_become_utc_iso(value, expected):
    from agent_reach.channels.reddit import _iso
    assert _iso(value) == expected


# ── OpenCLI Page runner ──


def test_page_eval_runs_script_through_opencli_page_api(monkeypatch, tmp_path):
    import json

    from agent_reach.backends import opencli
    from agent_reach.runtime import browser, browser_binding, run
    module = tmp_path / "dist" / "src" / "browser" / "page.js"
    module.parent.mkdir(parents=True)
    module.write_text("export class Page {}")
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", module))
    monkeypatch.setattr(browser_binding, "environment", lambda site: {"OPENCLI_PROFILE": "ctx1",
                                                                      "OPENCLI_WINDOW": "background"})
    saved = Mock()
    monkeypatch.setattr(browser, "save_session", saved)
    seen = {}

    def fake_run(argv, *, timeout, env=None, label=None, input_data=None, **kw):
        seen.update(argv=argv, env=env, input=input_data)
        return json.dumps({"ok": True, "data": {"kind": "ok", "rows": []}})

    monkeypatch.setattr(run, "run_cmd", fake_run)
    data = opencli.opencli_page_eval("reddit", "https://www.reddit.com/search/?q=x", "(() => 1)()", timeout=10)
    assert data == {"kind": "ok", "rows": []}
    argv = seen["argv"]
    assert argv[:3] == ["/usr/bin/node", "--input-type=module", "-e"]
    assert argv[4:] == [module.as_uri(), "ctx1", "https://www.reddit.com/search/?q=x", "reddit", "fresh", ""]
    assert seen["input"] == "(() => 1)()"  # the page script goes over stdin, never argv
    assert "closeWindow" in argv[3] and "'background'" in argv[3]
    saved.assert_called_once()


@pytest.mark.parametrize("stdout,code", [
    ('{"ok": false, "error": {"code": "", "message": "Browser Bridge extension is not connected"}}', "UPSTREAM_BROKEN"),
    ('{"ok": false, "error": {"code": "AUTH_REQUIRED", "message": "Please log in"}}', "NEED_LOGIN"),
    ("not json", "UPSTREAM_BROKEN"),
])
def test_page_eval_failures_use_opencli_error_mapping(monkeypatch, tmp_path, stdout, code):
    from agent_reach.backends import opencli
    from agent_reach.runtime import browser_binding, run
    from agent_reach.runtime.result import ReachError
    module = tmp_path / "page.js"
    module.write_text("")
    monkeypatch.setattr(opencli, "_page_module", lambda: ("node", module))
    monkeypatch.setattr(browser_binding, "environment", lambda site: {"OPENCLI_PROFILE": "ctx1"})
    monkeypatch.setattr(run, "run_cmd", lambda *a, **k: stdout)
    with pytest.raises(ReachError) as err:
        opencli.opencli_page_eval("reddit", "https://www.reddit.com/", "1", timeout=5)
    assert err.value.code == code


def test_page_api_is_unavailable_without_the_page_module(monkeypatch):
    from agent_reach.backends import opencli
    from agent_reach.runtime import bridge
    monkeypatch.setattr(bridge, "launch_spec", lambda: (["node", "/nowhere/dist/src/daemon.js"], "2.1.0"))
    assert opencli.opencli_page_api_available() is False


def _opencli(installed=True, broken=False, ready=True, hint=""):
    return Mock(installed=installed, broken=broken, ready=ready, hint=hint)


def test_pick_comments_gives_big_threads_replies_not_only_top_level():
    from agent_reach.channels.reddit import pick_comments
    rows = []
    for t in range(300):
        rows.append({"id": f"t{t}", "depth": 0})
        rows += [{"id": f"t{t}r{r}", "depth": 1} for r in range(3)]
    shown = pick_comments(rows, 200)
    assert len(shown) == 200
    assert sum(1 for c in shown if c["depth"] == 1) > 50
    kept = {c["id"] for c in shown}
    assert all(c["id"].split("r")[0] in kept for c in shown if c["depth"] == 1)


def test_pick_comments_hangs_an_orphan_reply_on_the_open_comment():
    from agent_reach.channels.reddit import pick_comments
    rows = [{"id": "a", "depth": 0}, {"id": "deep", "depth": 3}, {"id": "b", "depth": 0}]
    assert [c["id"] for c in pick_comments(rows, 2)] == ["a", "b"]
    assert [c["id"] for c in pick_comments(rows, 3)] == ["a", "deep", "b"]


def test_removed_post_is_flagged_from_its_body(monkeypatch):
    thread = _thread(n_top=1, replies=0, num_comments=1)
    thread["post"]["selftext"] = "[removed]"
    thread["post"]["removed"] = ""
    _page(monkeypatch, thread)
    item, = RedditChannel()._opencli_read(target="1yiq35d", timeout=30, comments=5)
    assert item["raw"]["removed"] == "removed"


# ── communities (Reddit's Communities search tab) ──


def _community(name, **extra):
    row = {"name": name, "id": f"t5_{name.lower()}", "description": f"About {name}.",
           "weekly_visitors": 291757, "weekly_contributions": 12444, "nsfw": False, "quarantined": False}
    row.update(extra)
    return row


def test_communities_read_the_communities_tab_and_add_member_counts(monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    calls = _page(monkeypatch, {"kind": "ok", "about": "ok", "rows": [
        _community("AI_Agents", members=502405, title="AI Agents", created_utc=1682702243.0, type="public"),
        _community("agentsofai", members=137787, title="AgentsOfAI", created_utc=1740009600, type="public"),
        _community("Agent_AI", weekly_visitors=999, weekly_contributions=38),  # its about request failed
        _community("extra"),
    ]})
    first, second, third = RedditChannel()._opencli_communities(query="AI agents", limit=3, timeout=30)
    assert len(calls) == 1 and calls[0]["site"] == "reddit" and calls[0]["mode"] == "reuse"
    url = urlsplit(calls[0]["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "www.reddit.com", "/search/")
    assert parse_qs(url.query) == {"q": ["AI agents"], "type": ["communities"]}
    # The JSON community search is refused on some networks; the page and per-community about data are not.
    assert "/subreddits/search.json" not in calls[0]["script"] and "about.json" in calls[0]["script"]
    assert first["title"] == "r/AI_Agents: AI Agents" and first["url"] == "https://www.reddit.com/r/AI_Agents/"
    assert first["author"] is None and first["published_at"] is None
    assert first["text"] == ("r/AI_Agents · 502,405 members · 291,757 weekly visitors · 12,444 weekly contributions"
                             " · since 2023-04-28\n\nAbout AI_Agents.")
    assert first["raw"] == {"name": "AI_Agents", "id": "t5_ai_agents", "title": "AI Agents",
                            "description": "About AI_Agents.", "members": 502405, "weekly_visitors": 291757,
                            "weekly_contributions": 12444, "created_at": "2023-04-28T17:17:23Z", "type": "public",
                            "nsfw": False, "quarantined": False}
    assert second["title"] == "r/agentsofai"  # a title that only repeats the name is left out
    assert third["text"] == "r/Agent_AI · 999 weekly visitors · 38 weekly contributions\n\nAbout Agent_AI."
    assert third["raw"]["members"] is None and third["raw"]["created_at"] is None


def test_communities_flag_nsfw_quarantined_and_non_public(monkeypatch):
    _page(monkeypatch, {"kind": "ok", "rows": [
        _community("spicy", nsfw=True, quarantined=True, type="restricted", weekly_visitors=None,
                   weekly_contributions=None, description=""),
    ]})
    (item,) = RedditChannel()._opencli_communities(query="x", limit=5, timeout=30)
    assert item["text"] == "r/spicy · NSFW · quarantined · restricted"
    assert item["raw"]["description"] is None and item["raw"]["nsfw"] is True


@pytest.mark.parametrize("result,code", [
    ({"kind": "ok", "rows": [], "empty": True}, "NOT_FOUND"),
    ({"kind": "ok", "rows": []}, "UPSTREAM_BROKEN"),
    ({"kind": "ok", "rows": [{"name": ""}]}, "UPSTREAM_BROKEN"),
    ({"kind": "malformed", "detail": "the search page showed no community cards"}, "UPSTREAM_BROKEN"),
    ({"kind": "blocked"}, "UPSTREAM_BROKEN"),
    ({"kind": "rate-limited"}, "RATE_LIMITED"),
    ({"kind": "login"}, "NEED_LOGIN"),
    ({"kind": "challenge"}, "PLATFORM_BLOCKED"),
    (None, "UPSTREAM_BROKEN"),
])
def test_community_search_failures_map_to_reach_codes(monkeypatch, result, code):
    from agent_reach.runtime.result import ReachError
    _page(monkeypatch, result)
    with pytest.raises(ReachError) as err:
        RedditChannel()._opencli_communities(query="x", limit=5, timeout=30)
    assert err.value.code == code


def test_blocked_warm_tab_community_search_gets_one_real_page_load(monkeypatch):
    calls = _page(monkeypatch, lambda url: {"kind": "need-page"} if len(calls) == 1 else
                  {"kind": "ok", "rows": [_community("python")]})
    items = RedditChannel()._opencli_communities(query="python", limit=5, timeout=30)
    assert [c["mode"] for c in calls] == ["reuse", "load"] and items[0]["raw"]["name"] == "python"


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 51}, {"query": "  "}])
def test_communities_reject_bad_input_before_any_request(monkeypatch, params):
    from agent_reach.runtime.dispatch import run_action
    calls = _page(monkeypatch, {"kind": "ok", "rows": [_community("python")]})
    out = run_action(RedditChannel(), "communities", {"query": "python", **params}, only_backend="opencli")
    assert out["error"]["code"] == "BAD_INPUT" and calls == []


def test_communities_need_the_page_api(monkeypatch):
    from agent_reach.channels import reddit
    from agent_reach.runtime.result import UPSTREAM_BROKEN, ReachError
    monkeypatch.setattr(reddit, "opencli_page_api_available", lambda: False)
    monkeypatch.setattr(reddit, "opencli_call", Mock(side_effect=AssertionError("no adapter exists for this")))
    with pytest.raises(ReachError) as err:
        RedditChannel()._opencli_communities(query="python", limit=5, timeout=30)
    assert err.value.code == UPSTREAM_BROKEN and "Page API" in err.value.message


def test_community_search_is_paced_like_post_search():
    from agent_reach.runtime import dispatch, state
    from agent_reach.runtime.clock import Clock
    dispatch._pace_browser("reddit", "read", Clock(10.0))
    assert "reddit" not in state.load().get("request_starts", {})
    dispatch._pace_browser("reddit", "communities", Clock(10.0))
    assert "reddit" in state.load()["request_starts"]


def test_skill_channel_table_lists_communities():
    from agent_reach.runtime.manage import render_skill
    assert "| reddit | optional | search, read, subreddit, communities |" in render_skill("en")
