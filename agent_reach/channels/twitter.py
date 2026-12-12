# -*- coding: utf-8 -*-
"""Twitter/X — OpenCLI in the Agent Reach browser (experimental)."""

import datetime as _dt
import re
from typing import Optional
from urllib.parse import urlsplit

from agent_reach.backends.opencli import opencli_call, opencli_items
from agent_reach.runtime.result import BAD_INPUT, UPSTREAM_BROKEN, ContentError, ReachError
from agent_reach.utils.url import host_matches

from .base import Action, Channel, Param

_TWITTER_LOGIN_HINT = (
    "Ask the user to log in to x.com in the Agent Reach dedicated browser. Never log in on their behalf."
)
#: /<handle>/status/<id>, /i/web/status/<id>, /i/status/<id> (also the old /statuses/ form).
_STATUS_PATH = re.compile(r"^/(?:[A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/([0-9]{1,25})(?:/|$)")
#: Public page title of one post: "Andrej Karpathy (@karpathy) on X".
_PAGE_TITLE = re.compile(r"^(?P<name>.+?) \(@(?P<handle>[A-Za-z0-9_]{1,15})\) on (?:X|Twitter)$")
#: Public page heading that carries the post text: `# Name on X: "text"`.
_PAGE_POST = re.compile(r'^#{1,6}\s+.+? on (?:X|Twitter): "(?P<text>.*)"(?:\s*/\s*(?:X|Twitter))?\s*$', re.M)


def _x(args, timeout: float) -> list:
    items = opencli_items(opencli_call("twitter", list(args), timeout=timeout, login_hint=_TWITTER_LOGIN_HINT))
    if not items:
        raise ReachError(UPSTREAM_BROKEN, "OpenCLI finished but returned no items")
    return items


def _status_id(target: str) -> Optional[str]:
    """The post id of an x.com/twitter.com status link or a bare numeric id, else None."""
    target = str(target).strip()
    if target.isdigit():
        return target
    if not host_matches(target, "x.com", "twitter.com"):
        return None
    try:
        match = _STATUS_PATH.match(urlsplit(target).path)
    except ValueError:
        return None
    return match.group(1) if match else None


def _iso(value) -> Optional[str]:
    """X's "Sun Feb 02 23:17:15 +0000 2025" as ISO 8601 UTC; other values unchanged."""
    try:
        moment = _dt.datetime.strptime(str(value), "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return value or None
    return moment.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _count(value) -> str:
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else str(value)


def _profile_item(item: dict) -> dict:
    """Fill url/author/text of an OpenCLI profile row; `raw` stays as returned."""
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    handle = str(raw.get("screen_name") or "").lstrip("@")
    if not handle:
        return item
    name = raw.get("name") or handle
    lines = [f"{name} (@{handle})" + (" · verified" if raw.get("verified") else "")]
    if raw.get("bio"):
        lines.append(str(raw["bio"]))
    for label, key in (("Location", "location"), ("Website", "url"), ("Joined", "created_at")):
        if raw.get(key):
            lines.append(f"{label}: {raw[key]}")
    counts = [f"{label}: {_count(raw[key])}" for label, key in
              (("Followers", "followers"), ("Following", "following"), ("Posts", "tweets"), ("Likes", "likes"))
              if raw.get(key) not in (None, "")]
    if counts:
        lines.append(" · ".join(counts))
    return {**item, "title": name, "url": f"https://x.com/{handle}", "author": handle, "text": "\n".join(lines)}


class TwitterChannel(Channel):
    name = "twitter"
    description = "Twitter/X 推文"

    # twitter-cli is not used here: even with explicit credentials it re-reads
    # browser cookies whenever verification fails.
    level = "experimental"
    login_url = "https://x.com/i/flow/login"
    tools = ("opencli",)
    prereqs = ("node", "chrome")

    def setup_problems(self):
        from agent_reach.runtime.browser_binding import setup_problems

        return setup_problems(self.name)

    actions = (
        Action(
            "search",
            "Search tweets",
            (
                Param("query", "what to search for"),
                Param("limit", "max results", required=False, type=int, default=5),
            ),
            (("opencli", "_opencli_search"),),
            live_test={"query": "openai", "limit": 2},
            public_web=("x.com/", "twitter.com/"),
        ),
        Action(
            "read",
            "Read one post by link: author, text, time (public page only as a checked fallback)",
            (Param("target", "x.com/twitter.com post link or post id"),),
            (("opencli", "_opencli_read"),),
            public_web=("x.com/", "twitter.com/"),
        ),
        Action(
            "profile",
            "A user's profile",
            (Param("username", "handle without @"),),
            (("opencli", "_opencli_profile"),),
            live_test={"username": "OpenAI"},
        ),
        Action(
            "tweets",
            "A user's recent tweets",
            (
                Param("username", "handle without @"),
                Param("limit", "max tweets", required=False, type=int, default=5),
            ),
            (("opencli", "_opencli_tweets"),),
        ),
        Action(
            "thread",
            "A tweet with its replies",
            (Param("target", "tweet id or link"),),
            (("opencli", "_opencli_thread"),),
        ),
    )

    def can_handle(self, url: str) -> bool:
        return host_matches(url, "x.com", "twitter.com")

    def reads(self, url: str) -> bool:
        # Only post links; profiles, searches and other x.com pages stay with the Web reader.
        return self.can_handle(url) and _status_id(url) is not None

    def validate_params(self, action: str, params: dict) -> None:
        if action == "read" and _status_id(params["target"]) is None:
            raise ReachError(BAD_INPUT, "target must be an x.com/twitter.com post link (…/status/<id>) or a post id")

    def public_item(self, action: str, params: dict, item: dict) -> Optional[dict]:
        """Accept a public post page only when it names the author and carries the post text."""
        if action != "read":
            return item
        title = _PAGE_TITLE.match(str(item.get("title") or "").strip())
        post = _PAGE_POST.search(str(item.get("text") or ""))
        if not title or not post or not post.group("text").strip():
            return None
        handle = title.group("handle")
        return {**item, "title": None, "author": handle, "text": post.group("text").strip(),
                "url": f"https://x.com/{handle}/status/{_status_id(params['target'])}"}

    # ── unified entry backends ──

    def _opencli_search(self, *, query: str, limit: int, timeout: float) -> list:
        return _x(["search", query, "--limit", str(limit)], timeout)[:limit]

    def _opencli_read(self, *, target: str, timeout: float) -> list:
        tweet_id = _status_id(target)
        if tweet_id is None:
            raise ReachError(BAD_INPUT, "target must be an x.com/twitter.com post link or a post id")
        # `thread` returns the conversation: parents first, then the post, then replies.
        rows = opencli_items(opencli_call("twitter", ["thread", tweet_id], timeout=timeout,
                                          login_hint=_TWITTER_LOGIN_HINT))
        post = next((row for row in rows if str((row.get("raw") or {}).get("id")) == tweet_id), None)
        if post is None:
            # X answered, but without this post (deleted, withheld, or never existed).
            # That says nothing about the tool's health, so it is not paused; the
            # checked public page then decides between "not found" and readable.
            raise ContentError(UPSTREAM_BROKEN, f"X returned no post with id {tweet_id}")
        return [{**post, "title": None, "published_at": _iso(post.get("published_at"))}]

    def _opencli_profile(self, *, username: str, timeout: float) -> list:
        return [_profile_item(item) for item in _x(["profile", username.lstrip("@")], timeout)[:1]]

    def _opencli_tweets(self, *, username: str, limit: int, timeout: float) -> list:
        return _x(["tweets", username.lstrip("@"), "--limit", str(limit)], timeout)[:limit]

    def _opencli_thread(self, *, target: str, timeout: float) -> list:
        tweet_id = _status_id(target) or str(target).rstrip("/").split("/")[-1].split("?")[0]
        return _x(["thread", tweet_id], timeout)
