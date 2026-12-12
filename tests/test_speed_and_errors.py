"""Warm OpenCLI tabs, search spacing, and OpenCLI error codes that are answers, not breakage."""

import json

import pytest

from agent_reach.backends.opencli import _opencli_error
from agent_reach.runtime import dispatch
from agent_reach.runtime.browser_binding import warm_tab_slots
from agent_reach.runtime.result import BAD_INPUT, NOT_FOUND, UPSTREAM_BROKEN


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("OPENCLI_SITE_SLOTS", "AGENT_REACH_WARM_TABS", "AGENT_REACH_SEARCH_INTERVAL"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("site", ["twitter", "reddit", "linkedin"])
def test_research_sites_reuse_one_warm_tab(site):
    assert warm_tab_slots(site) == f"{site}:1"


def test_other_sites_keep_a_new_tab_per_call():
    assert warm_tab_slots("xiaohongshu") == ""


def test_user_pool_wins_and_is_kept(monkeypatch):
    monkeypatch.setenv("OPENCLI_SITE_SLOTS", "twitter:2:1000-2000,weibo:1")
    assert warm_tab_slots("twitter") == "twitter:2:1000-2000,weibo:1"
    assert warm_tab_slots("reddit") == "twitter:2:1000-2000,weibo:1,reddit:1"


def test_warm_tabs_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("AGENT_REACH_WARM_TABS", "0")
    assert warm_tab_slots("twitter") == ""


def test_search_interval_default_and_override(monkeypatch):
    assert dispatch._search_interval() == dispatch.BROWSER_SEARCH_INTERVAL == 5.0
    monkeypatch.setenv("AGENT_REACH_SEARCH_INTERVAL", "12")
    assert dispatch._search_interval() == 12.0
    monkeypatch.setenv("AGENT_REACH_SEARCH_INTERVAL", "0")
    assert dispatch._search_interval() == 0.0
    for bad in ("-3", "soon"):
        monkeypatch.setenv("AGENT_REACH_SEARCH_INTERVAL", bad)
        assert dispatch._search_interval() == 5.0


def _envelope(code, message, hint=""):
    return json.dumps({"ok": False, "error": {"code": code, "message": message, "hint": hint}})


def test_x_user_not_found_is_not_found():
    err = _opencli_error(_envelope("EMPTY_RESULT", "twitter profile returned no data", "User @zznosuch918273 not found"),
                         "", "twitter")
    assert err.code == NOT_FOUND


def test_not_found_hint_elsewhere_stays_ambiguous():
    # Instagram says "not found" when the login is missing: not a final answer.
    err = _opencli_error(_envelope("EMPTY_RESULT", "instagram profile returned no data", "User not found"),
                         "", "instagram")
    assert err.code == UPSTREAM_BROKEN


def test_generic_empty_result_is_not_not_found():
    err = _opencli_error(_envelope("EMPTY_RESULT", "twitter search returned no data",
                                   "The page structure may have changed, or you may need to log in"), "", "twitter")
    assert err.code != NOT_FOUND


def test_opencli_argument_error_is_bad_input():
    err = _opencli_error(_envelope("ARGUMENT", "twitter profile username must be a valid Twitter/X handle",
                                   "Example: opencli twitter profile @jack"), "", "twitter")
    assert err.code == BAD_INPUT


def test_x_profile_rejects_impossible_handle_before_any_call(monkeypatch):
    from unittest.mock import Mock

    from agent_reach.channels import twitter
    from agent_reach.runtime.dispatch import run_action
    call = Mock()
    monkeypatch.setattr(twitter, "opencli_call", call)
    out = run_action(twitter.TwitterChannel(), "profile", {"username": "zz_no_such_user_918273"}, only_backend="opencli")
    assert out["error"]["code"] == BAD_INPUT
    call.assert_not_called()
