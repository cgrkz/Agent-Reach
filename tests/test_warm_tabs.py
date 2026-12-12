"""Warm tabs: page scripts and OpenCLI adapters reuse one tab per query slot."""

import json
from unittest.mock import Mock

import pytest

from agent_reach.backends import opencli
from agent_reach.runtime import browser, browser_binding, run
from agent_reach.runtime.result import ReachError


def _opencli_tree(tmp_path, site="twitter", name="thread"):
    root = tmp_path / "opencli"
    page = root / "dist" / "src" / "browser" / "page.js"
    page.parent.mkdir(parents=True)
    page.write_text("export class Page {}")
    (root / "dist" / "src" / "registry.js").write_text("export function getRegistry() {}")
    adapter = root / "clis" / site / f"{name}.js"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("")
    return root, page


@pytest.fixture
def fake_env(monkeypatch):
    monkeypatch.setattr(browser_binding, "environment", lambda site: {"OPENCLI_PROFILE": "ctx1"})
    monkeypatch.setattr(browser, "save_session", Mock())


def test_held_site_slot_names_the_lock_this_process_got(monkeypatch):
    held = []

    def fake_wait(names, wait, message):
        stack = __import__("contextlib").ExitStack()
        stack.held_name = names[-1]
        held.append(names)
        return stack

    monkeypatch.setattr(browser_binding, "_wait_any", fake_wait)
    monkeypatch.setattr(browser_binding, "execution_lock", lambda name: __import__("contextlib").nullcontext())
    assert browser_binding.held_site_slot("reddit") == 0
    with browser_binding.query_slot("reddit"):
        assert browser_binding.held_site_slot("reddit") == browser_binding.SITE_SLOTS - 1
    assert browser_binding.held_site_slot("reddit") == 0  # released with the slot


def test_try_any_records_which_name_it_holds(monkeypatch):
    def lock(name):
        if name == "a":
            raise ReachError("BUSY", "taken")
        return __import__("contextlib").nullcontext()

    monkeypatch.setattr(browser_binding, "execution_lock", lock)
    stack = browser_binding._try_any(["a", "b"])
    assert stack.held_name == "b"
    stack.close()


def test_page_eval_reuse_mode_uses_the_slot_warm_tab(monkeypatch, tmp_path, fake_env):
    _, page = _opencli_tree(tmp_path)
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", page))
    monkeypatch.setattr(browser_binding, "_HELD_SITE_SLOTS", {"reddit": 1})
    seen = {}

    def fake_run(argv, *, timeout, env=None, label=None, input_data=None, **kw):
        seen.update(argv=argv, input=input_data)
        return json.dumps({"ok": True, "data": {"kind": "ok"}, "navigated": False})

    monkeypatch.setattr(run, "run_cmd", fake_run)
    assert opencli.opencli_page_eval("reddit", "https://www.reddit.com/", "1", timeout=5, mode="reuse") == {"kind": "ok"}
    assert seen["argv"][-2:] == ["reuse", "site:reddit:warm1"]
    runner = seen["argv"][3]
    assert "__NAVIGATED__" in runner and "location.href" in runner
    assert "if (mode === 'fresh') await page.closeWindow" in runner  # warm tabs stay open


def test_page_eval_rejects_unknown_mode(monkeypatch, tmp_path, fake_env):
    _, page = _opencli_tree(tmp_path)
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", page))
    with pytest.raises(ValueError):
        opencli.opencli_page_eval("reddit", "https://www.reddit.com/", "1", timeout=5, mode="sometimes")


def test_warm_adapter_passes_kwargs_stop_and_session(monkeypatch, tmp_path, fake_env):
    root, page = _opencli_tree(tmp_path)
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", page))
    monkeypatch.setattr(browser_binding, "_HELD_SITE_SLOTS", {"twitter": 0})
    seen = {}

    def fake_run(argv, *, timeout, env=None, label=None, **kw):
        seen.update(argv=argv, kw=kw)
        return json.dumps({"ok": True, "data": [{"id": "1"}]})

    monkeypatch.setattr(run, "run_cmd", fake_run)
    assert opencli.opencli_adapter_available("twitter", "thread")
    rows = opencli.opencli_warm_adapter("twitter", "thread", {"tweet-id": "1", "limit": 50}, timeout=5,
                                        stop=("/TweetDetail", 1, {"data": {}}))
    assert rows == [{"id": "1"}]
    argv = seen["argv"]
    assert argv[4:7] == [page.as_uri(), (root / "dist/src/registry.js").as_uri(),
                         (root / "clis/twitter/thread.js").as_uri()]
    assert argv[7:] == ["ctx1", "site:twitter:warm0", "twitter", "thread",
                        json.dumps({"tweet-id": "1", "limit": 50}), json.dumps(["/TweetDetail", 1, {"data": {}}]), "{}"]
    assert "cmd.access !== 'read'" in argv[3]  # never runs a write command
    browser.save_session.assert_called_once()


def test_warm_adapter_error_maps_like_opencli(monkeypatch, tmp_path, fake_env):
    _, page = _opencli_tree(tmp_path)
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", page))
    monkeypatch.setattr(run, "run_cmd", lambda argv, **kw: json.dumps(
        {"ok": False, "error": {"code": "AUTH_REQUIRED", "message": "Not logged into x.com (no ct0 cookie)"}}))
    with pytest.raises(ReachError) as err:
        opencli.opencli_warm_adapter("twitter", "thread", {}, timeout=5, login_hint="log in")
    assert err.value.code == "NEED_LOGIN"


def test_adapter_unavailable_without_registry(monkeypatch, tmp_path):
    root, page = _opencli_tree(tmp_path)
    (root / "dist" / "src" / "registry.js").unlink()
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", page))
    assert not opencli.opencli_adapter_available("twitter", "thread")


@pytest.mark.parametrize("limit,pages", [(1, 1), (25, 1), (26, 2), (50, 2), (100, 4), (500, 5)])
def test_thread_pages_cover_the_limit(limit, pages):
    from agent_reach.channels.twitter import _thread_pages
    assert _thread_pages(limit) == pages


def test_x_read_uses_one_tweetdetail_page_on_the_warm_tab(monkeypatch):
    from agent_reach.channels import twitter
    calls = []
    monkeypatch.setattr(twitter, "opencli_adapter_available", lambda site, name: True)

    def adapter(site, name, kwargs, *, timeout, login_hint, stop):
        calls.append((site, name, kwargs, stop))
        return [{"id": "9", "author": "a", "text": "post", "url": "https://x.com/a/status/9"}]

    monkeypatch.setattr(twitter, "opencli_warm_adapter", adapter)
    monkeypatch.setattr(twitter, "opencli_call", Mock(side_effect=AssertionError("CLI must not run")))
    [item] = twitter.TwitterChannel()._opencli_read(target="https://x.com/a/status/9", timeout=5)
    assert item["url"].endswith("/status/9")
    assert calls == [("twitter", "thread", {"tweet-id": "9", "limit": 50, "top-by-engagement": 0},
                      ("/TweetDetail", 1, {"data": {}}))]


def test_x_read_of_a_post_x_does_not_return_is_not_found(monkeypatch):
    from agent_reach.channels import twitter
    monkeypatch.setattr(twitter, "opencli_adapter_available", lambda site, name: True)
    monkeypatch.setattr(twitter, "opencli_warm_adapter", lambda *a, **k: [])
    with pytest.raises(ReachError) as err:
        twitter.TwitterChannel()._opencli_read(target="1999999999999999999", timeout=5)
    assert err.value.code == "NOT_FOUND"


def test_x_read_without_the_post_on_the_cli_path_lets_the_public_page_decide(monkeypatch):
    from agent_reach.channels import twitter
    from agent_reach.runtime.result import ContentError
    monkeypatch.setattr(twitter, "opencli_adapter_available", lambda site, name: False)
    monkeypatch.setattr(twitter, "opencli_call", lambda *a, **k: [{"id": "5", "text": "other"}])
    with pytest.raises(ContentError):
        twitter.TwitterChannel()._opencli_read(target="9", timeout=5)


def test_reddit_reuse_falls_back_to_a_page_load(monkeypatch):
    from agent_reach.channels import reddit
    modes = []

    def page_eval(site, url, script, *, timeout, login_hint="", mode="fresh"):
        modes.append(mode)
        return {"kind": "need-page"} if mode == "reuse" else {"kind": "ok", "rows": []}

    monkeypatch.setattr(reddit, "opencli_page_eval", page_eval)
    assert reddit._page_eval("https://www.reddit.com/r/x/", "1", timeout=5, mode="reuse") == {"kind": "ok", "rows": []}
    assert modes == ["reuse", "load"]


def test_reddit_reuse_success_needs_one_call(monkeypatch):
    from agent_reach.channels import reddit
    modes = []

    def page_eval(site, url, script, *, timeout, login_hint="", mode="fresh"):
        modes.append(mode)
        return {"kind": "ok", "rows": [1]}

    monkeypatch.setattr(reddit, "opencli_page_eval", page_eval)
    reddit._page_eval("https://www.reddit.com/", "1", timeout=5, mode="reuse")
    assert modes == ["reuse"]


def test_reddit_scripts_branch_on_navigation():
    from agent_reach.channels import reddit
    assert "if (!__NAVIGATED__)" in reddit._SEARCH_JS and "fetch(PAGE" in reddit._SEARCH_JS
    assert "rows.length < LIMIT && __NAVIGATED__" in reddit._SUBREDDIT_JS
    assert "window.scrollTo" in reddit._SUBREDDIT_JS  # loads more posts only on a loaded page


def test_warm_tabs_off_gives_fresh_tabs_and_the_cli(monkeypatch, tmp_path, fake_env):
    _, page = _opencli_tree(tmp_path)
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", page))
    monkeypatch.setenv("AGENT_REACH_WARM_TABS", "0")
    seen = {}

    def fake_run(argv, *, timeout, env=None, label=None, input_data=None, **kw):
        seen.update(argv=argv)
        return json.dumps({"ok": True, "data": {}})

    monkeypatch.setattr(run, "run_cmd", fake_run)
    opencli.opencli_page_eval("reddit", "https://www.reddit.com/", "1", timeout=5, mode="reuse")
    assert seen["argv"][-2:] == ["fresh", ""]
    assert not opencli.opencli_adapter_available("twitter", "thread")


def test_warm_adapter_skip_goto_is_passed_and_handled(monkeypatch, tmp_path, fake_env):
    _, page = _opencli_tree(tmp_path, name="article")
    monkeypatch.setattr(opencli, "_page_module", lambda: ("/usr/bin/node", page))
    seen = {}
    monkeypatch.setattr(run, "run_cmd", lambda argv, **kw: seen.update(argv=argv) or json.dumps({"ok": True, "data": []}))
    opencli.opencli_warm_adapter("twitter", "article", {"tweet-id": "1"}, timeout=5, skip_goto=r"^https://x\.com/i/status/\d+$")
    assert json.loads(seen["argv"][-1]) == {"skipGoto": r"^https://x\.com/i/status/\d+$"}
    assert "prop === 'goto' && skipGoto" in seen["argv"][3] and "prop === 'wait' && skipGoto" in seen["argv"][3]
