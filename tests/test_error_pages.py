"""A reader's HTTP 200 for a 404, block or sign-up page is not content.

Fixtures mirror real Jina Reader answers (structure and boilerplate kept,
article bodies replaced): X's "Post Not Found" page, Reddit's network-security
block, LinkedIn's multilingual 404 page and sign-up walls, next to real
LinkedIn/X pages that also carry "Agree & Join LinkedIn" banners and "Log in"
links and must stay readable.
"""

from unittest.mock import Mock

import pytest

from agent_reach.channels.web import WebChannel, _parse_jina, page_problem
from agent_reach.runtime import state
from agent_reach.runtime.dispatch import run_action

LI_BANNER = (
    "Agree & Join LinkedIn\n\n"
    "By clicking Continue to join or sign in, you agree to LinkedIn’s "
    "[User Agreement](https://www.linkedin.com/legal/user-agreement?trk=linkedin-tc_auth-button_user-agreement), "
    "[Privacy Policy](https://www.linkedin.com/legal/privacy-policy?trk=linkedin-tc_auth-button_privacy-policy), and "
    "[Cookie Policy](https://www.linkedin.com/legal/cookie-policy?trk=linkedin-tc_auth-button_cookie-policy).\n\n"
)
LI_SIGN_IN_FORM = (
    "## Sign in to view more content\n\nCreate your free account or sign in to continue your search\n\n"
    "Email or phone\n\nPassword\n\nShow\n\n[Forgot password?](https://www.linkedin.com/uas/request-password-reset)"
    " Sign in\n\nor\n\nNew to LinkedIn? [Join now](https://www.linkedin.com/signup)\n\n"
)
BODY = ("Agents need an explicit contract for every tool they call, plus a log the operator can read. "
        "We ran thirty of them in production for a quarter and wrote down what broke. ") * 40

X_NOT_FOUND = (
    "[](https://x.com/)\n\n## Post\n\n[Log in](https://x.com/i/jf/onboarding/web?mode=login)"
    "[Sign up](https://x.com/i/jf/onboarding/web?mode=signup)\n\n"
    "![Image 1: We're unable to show this content](https://pbs.twimg.com/media/GxJIrSUagAAK-ZP?format=webp)\n\n"
    "## We're unable to show this content\n\nThe content may be private, deleted or only available on the app.\n\n"
    "Hmm...this page doesn’t exist. Try searching for something else.\n\n[Search](https://x.com/search)\n\n"
    "## Log in or sign up for X\n\nSee what’s happening and join the conversation\n\n"
    "[Terms](https://x.com/tos)·[Privacy](https://x.com/privacy)·More© 2026 X Corp."
)
X_SHORT_REAL_POST = (
    "## Post\n\n## Post\n\n## Elon Musk on X: \"@karpathy Hmm\"\n\n## Conversation\n\n"
    "*   There's a new kind of coding I call \"vibe coding\", where you fully give in to the vibes.\n"
    "*   [![Image 1: Elon Musk](https://pbs.twimg.com/profile_images/1/a_normal.jpg)](https://x.com/elonmusk) \nHmm\n"
    "*   [Log in](https://x.com/login) to see more replies."
)
REDDIT_BLOCKED = (
    "You've been blocked by network security.\n\n"
    "To continue, log in to your Reddit account or use your developer token\n\n"
    "If you think you've been blocked by mistake, file a ticket below and we'll look into it.\n\n"
    "[Log in](https://www.reddit.com/login/)[File a ticket](https://support.reddithelp.com/hc/en-us/requests/new)"
)
_LANGS = [("لم يتم العثور على الصفحة", "عفواً، لم نتمكن من العثور على الصفحة التي تبحث عنها."),
          ("Seite nicht gefunden", "Die gewünschte Seite konnte leider nicht gefunden werden."),
          ("Page not found", "Uh oh, we can’t seem to find the page you’re looking for."),
          ("Página no encontrada", "Vaya, parece que no podemos encontrar la página que buscas."),
          ("ページが見つかりませんでした", "申し訳ありません。お探しのページが見つかりません。")] * 6
LI_NOT_FOUND = "選擇語言\n\n" + "".join(
    f"## {head}\n\n## {line} [Help](https://www.linkedin.com/help/linkedin?trk=404_page \"Help\")\n\n"
    f"[Go to your feed](https://www.linkedin.com/feed/?trk=404_page \"Go to your feed\")\n\n"
    for head, line in _LANGS)
LI_SIGN_UP_WALL = (LI_BANNER + "[Skip to main content](https://www.linkedin.com/authwall?trk=gf&trkInfo=AQG)"
                   "[LinkedIn](https://www.linkedin.com/?trk=guest_homepage-basic_nav-header-logo)\n\n"
                   "## Join LinkedIn\n\nMake the most of your professional life\n\nEmail\n\nPassword (6+ characters)\n\n"
                   + LI_SIGN_IN_FORM * 4)
LI_HOMEPAGE = ("## Welcome to your professional community\n\nNew to LinkedIn? [Join now](https://www.linkedin.com/signup)\n\n"
               "## Explore top LinkedIn content\n\nDiscover relevant posts and expert insights — curated by topic.\n\n"
               + "*   [Career](https://www.linkedin.com/top-content/career/)\n" * 80)


@pytest.mark.parametrize("title,text,code", [
    ("Post Not Found - X | 404 Error", X_NOT_FOUND, "NOT_FOUND"),
    ("LinkedIn", LI_NOT_FOUND, "NOT_FOUND"),
    (None, REDDIT_BLOCKED, "UPSTREAM_BROKEN"),
    ("Sign Up | LinkedIn", LI_SIGN_UP_WALL, "UPSTREAM_BROKEN"),
    ("LinkedIn: Log In or Sign Up", LI_HOMEPAGE, "UPSTREAM_BROKEN"),
    ("Access Denied", "You don't have permission to access this page on this server. Reference #18.1", "UPSTREAM_BROKEN"),
    ("Too Many Requests", "Too many requests. Please slow down.", "UPSTREAM_BROKEN"),
    ("Example", "Please verify you are a human to continue. Complete the captcha below.", "UPSTREAM_BROKEN"),
])
def test_error_pages_are_recognized(title, text, code):
    problem = page_problem(title, text)
    assert problem is not None and problem.code == code


@pytest.mark.parametrize("title,text", [
    # Real LinkedIn post/article/company/profile pages carry the same banner and sign-in forms.
    ("I built a complete LinkedIn AI Agent System. | Kai Almonte | 118 comments", LI_BANNER + BODY + LI_SIGN_IN_FORM),
    ("We Have 30 AI Agents in Production. Here Are the Top 5 Issues", LI_BANNER + LI_SIGN_IN_FORM + BODY),
    ("Anthropic | LinkedIn", LI_BANNER + BODY),
    ("My annual letter: Building the frontier ecosystem", "Sign in to view Satya’s full profile\n\n" + BODY),
    # A short real X post page: "Log in" links and little text.
    ("Elon Musk (@elonmusk) on X", X_SHORT_REAL_POST),
    # Pages *about* errors are content.
    ("404 Not Found - HTTP | MDN", "The HTTP 404 Not Found client error response status code indicates that "
     "the server cannot find the requested resource. " * 30),
    ("429 Too Many Requests - HTTP | MDN", "The HTTP 429 Too Many Requests status code indicates the client "
     "sent too many requests in a given amount of time. " * 30),
    ("Sign in with Apple: a developer's guide", BODY),
    ("Module not found error when importing torch · Issue #12 · example/repo", BODY),
    ("Article | 404 Media", BODY),
    ("A short note", "Build SQL pipelines. Python required.\n[Sign in to apply](https://www.linkedin.com/login)"),
])
def test_real_pages_with_login_links_or_error_topics_pass(title, text):
    assert page_problem(title, text) is None


def test_reported_status_and_login_redirect_decide_long_pages():
    long_404 = "[Sign in](https://github.com/login)\n" + "*   [Product](https://github.com/features)\n" * 300
    assert page_problem("Build software better, together", long_404 + "![Image 12: 404 “This is not the web page”]",
                        status=404).code == "NOT_FOUND"
    # A long page served with 404 that names no error (single-page apps) is left alone.
    assert page_problem("Docs", BODY, status=404) is None
    wall = page_problem("LinkedIn", BODY, url="https://www.linkedin.com/in/someone/",
                        final_url="https://www.linkedin.com/authwall?trk=gf")
    assert wall is not None and wall.code == "UPSTREAM_BROKEN"
    assert page_problem("LinkedIn", BODY, url="https://www.linkedin.com/login",
                        final_url="https://www.linkedin.com/login") is None


def test_empty_jina_title_does_not_swallow_the_next_header():
    body = ("Title: \n\nURL Source: https://www.reddit.com/r/a/comments/b/c/\n\n"
            "Warning: Target URL returned error 403: Forbidden\n\nMarkdown Content:\n" + REDDIT_BLOCKED)
    assert _parse_jina("https://www.reddit.com/r/a/comments/b/c/", body)["title"] is None


def _jina(title, text, *, status=None, final=None):
    lines = [f"Title: {title}", "", "URL Source: https://example.com/page", ""]
    if final:
        lines += [f"Final URL: {final}", ""]
    if status:
        lines += [f"Warning: Target URL returned error {status}: Error", ""]
    return "\n".join(lines + ["Markdown Content:", text])


def test_web_read_reports_a_not_found_page_as_not_found(monkeypatch):
    monkeypatch.setattr(WebChannel, "read", lambda self, url, timeout=30: _jina("Post Not Found - X | 404 Error", X_NOT_FOUND))
    exa = Mock(side_effect=AssertionError("a not-found page is an answer; no second reader needed"))
    monkeypatch.setattr("agent_reach.channels.web._exa_call", exa)
    out = run_action(WebChannel(), "read", {"target": "https://x.com/karpathy/status/1886192184808149382"})
    assert not out["ok"] and out["error"]["code"] == "NOT_FOUND" and out["items"] == []
    exa.assert_not_called()


def test_web_read_block_page_tries_exa_and_never_pauses_jina(monkeypatch):
    monkeypatch.setattr(WebChannel, "read", lambda self, url, timeout=30: _jina("", REDDIT_BLOCKED, status=403))
    monkeypatch.setattr("agent_reach.channels.web._exa_call",
                        lambda tool, arguments, timeout: "Title: Real post\nURL: https://example.com/page\n\n" + BODY)
    out = run_action(WebChannel(), "read", {"target": "https://example.com/page"})
    assert out["ok"] and out["backend"] == "exa"
    assert out["meta"]["attempts"][0]["backend"] == "jina" and out["meta"]["attempts"][0]["result"] == "UPSTREAM_BROKEN"
    assert "jina" not in state.load().get("backend_health", {}).get("web", {}).get("read", {})


def test_web_read_rejects_the_same_error_page_from_exa(monkeypatch):
    monkeypatch.setattr(WebChannel, "read", lambda self, url, timeout=30: _jina("Sign Up | LinkedIn", LI_SIGN_UP_WALL))
    monkeypatch.setattr("agent_reach.channels.web._exa_call",
                        lambda tool, arguments, timeout: "Title: Sign Up | LinkedIn\nURL: https://example.com/page\n\n"
                        + LI_SIGN_UP_WALL)
    out = run_action(WebChannel(), "read", {"target": "https://www.linkedin.com/in/zz-no-such-person/"})
    assert not out["ok"] and out["error"]["code"] == "UPSTREAM_BROKEN"
    assert "sign-up" in out["error"]["message"]


def test_web_read_keeps_real_pages(monkeypatch):
    monkeypatch.setattr(WebChannel, "read", lambda self, url, timeout=30: _jina("Anthropic | LinkedIn", LI_BANNER + BODY))
    out = run_action(WebChannel(), "read", {"target": "https://www.linkedin.com/company/anthropicresearch/"})
    assert out["ok"] and out["items"][0]["title"] == "Anthropic | LinkedIn"


def test_opencli_empty_result_with_site_404_is_not_found_but_other_404s_stay_ambiguous():
    from agent_reach.backends.opencli import _opencli_error
    reddit = _opencli_error("ok: false\nerror:\n  code: EMPTY_RESULT\n"
                            "  message: Reddit post zzzzzz9 is not accessible (HTTP 404). returned no data\n", "")
    assert reddit.code == "NOT_FOUND"
    forbidden = _opencli_error("ok: false\nerror:\n  code: EMPTY_RESULT\n"
                               "  message: Reddit post abc is not accessible (HTTP 403). returned no data\n", "")
    assert forbidden.code == "UPSTREAM_BROKEN"
    instagram = _opencli_error("ok: false\nerror:\n  code: UNKNOWN\n"
                               "  message: HTTP 404 - make sure you are logged in to Instagram\n", "")
    assert instagram.code == "UPSTREAM_BROKEN"


def test_exa_failing_to_fetch_one_page_does_not_pause_or_cool_down_exa(monkeypatch):
    import json as _json
    monkeypatch.setattr(WebChannel, "read", lambda self, url, timeout=30: _jina("Sign Up | LinkedIn", LI_SIGN_UP_WALL))
    payload = {"result": {"isError": True, "content": [{"type": "text", "text":
               "Error fetching URL(s): https://www.linkedin.com/in/zz-no-such-person/: ENTITY_NOT_FOUND"}]}}
    monkeypatch.setattr("agent_reach.channels.web.http_request", lambda *a, **k: _json.dumps(payload).encode())
    out = run_action(WebChannel(), "read", {"target": "https://www.linkedin.com/in/zz-no-such-person/"})
    assert not out["ok"] and out["error"]["code"] == "UPSTREAM_BROKEN"
    saved = state.load()
    assert not saved.get("backend_health", {}).get("web", {}).get("read")
    assert not saved.get("cooldowns", {}).get("web")
