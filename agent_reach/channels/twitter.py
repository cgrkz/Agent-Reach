# -*- coding: utf-8 -*-
"""Twitter/X — OpenCLI in the Agent Reach browser (experimental).

Read-only by design: only the OpenCLI [read] commands in READ_COMMANDS are ever
run. Posting, replying, liking, following, bookmarking, list editing, DMs and
the user's notifications/bookmarks are not exposed.
"""

import datetime as _dt
import json
import re
from typing import Optional
from urllib.parse import quote, urlsplit

from agent_reach.backends.opencli import (
    opencli_adapter_available,
    opencli_call,
    opencli_items,
    opencli_page_api_available,
    opencli_page_eval,
    opencli_warm_adapter,
)
from agent_reach.runtime.result import (
    BAD_INPUT,
    NEED_LOGIN,
    NOT_FOUND,
    RATE_LIMITED,
    UPSTREAM_BROKEN,
    ContentError,
    ReachError,
    make_item,
)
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
#: An X Article link: /i/article/<id> (or /<handle>/article/<id>).
_ARTICLE_PATH = re.compile(r"^/(?:i|[A-Za-z0-9_]{1,15})/articles?/([0-9]{1,25})/?$")
#: A list link: /i/lists/<id>.
_LIST_PATH = re.compile(r"^/i/lists/([0-9]{1,25})(?:/|$)")
_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
#: Profile paths that are X pages, not handles.
_NOT_HANDLES = frozenset({"i", "home", "explore", "search", "notifications", "messages", "settings", "login",
                          "signup", "compose", "hashtag", "intent", "share"})

#: Every `opencli twitter <command>` this channel can run; all are [read] in OpenCLI 2.1.0.
READ_COMMANDS = frozenset({"search", "thread", "profile", "tweets", "article", "trending", "list-tweets",
                           "followers", "following"})
#: Upper bounds that keep account-list and list-timeline reads low-volume.
#: Upper limits per action. A search for 100 posts takes about 8 s, one for 200
#: took 14-21 s of the 30 s budget, and larger ones ran past it: the timeout
#: then paused X search for every agent. A thread reads at most 5 pages.
LIMITS = {"search": 100, "tweets": 100, "thread": 200, "trending": 50, "list": 100, "followers": 100,
          "following": 100}

# X removed the data-testid hooks OpenCLI 2.1.0's followers/following/trending
# adapters wait for ("Selector not found: [data-testid=primaryColumn]",
# "No trends found"), while the pages still render for a signed-in browser.
# These scripts read what the page shows: profile links in the main column
# (minus the sidebar, found through its search box) and trend links, whose
# search URL carries the topic. Read-only: they only look and scroll.
_ACCOUNTS_JS = r"""
(async () => {
  const LIMIT = __LIMIT__, TARGET = __TARGET__.toLowerCase(), RESERVED = new Set(__RESERVED__);
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const text = () => (document.body && document.body.innerText) || '';
  const handleOf = (a) => { const m = (a.getAttribute('href') || '').match(/^\/([A-Za-z0-9_]{1,15})$/); return m ? m[1] : ''; };
  function sidebar() {
    let el = document.querySelector('[data-testid="SearchBox_Search_Input"]'), best = null;
    while (el && el.tagName !== 'MAIN') {
      if (el.querySelector(`a[href$="/followers" i], a[href$="/following" i]`)) break;
      best = el; el = el.parentElement;
    }
    return best;
  }
  const order = [], info = {};
  // Links per handle (case-insensitive) in the main column, minus the sidebar.
  function linksByHandle() {
    const main = document.querySelector('main');
    const per = new Map();
    if (!main) return per;
    const side = sidebar();
    for (const a of main.querySelectorAll('a[href^="/"]')) {
      if (side && side.contains(a)) continue;
      const h = handleOf(a), low = h.toLowerCase();
      if (!h || low === TARGET || RESERVED.has(low)) continue;
      if (!per.has(low)) per.set(low, []);
      per.get(low).push(a);
    }
    return per;
  }
  // An account row links its photo and its name besides its @handle; an @mention
  // in someone's bio is a single "@name" link, so it never counts as an account.
  const isRow = (links) => links.some((a) => !((a.innerText || '').trim().startsWith('@')));
  function card(a, rows) {
    let el = a;
    for (let i = 0; i < 8 && el.parentElement; i++) {
      const up = el.parentElement;
      if ([...up.querySelectorAll('a[href^="/"]')].some((x) => { const h = handleOf(x).toLowerCase(); return h && rows.has(h) && h !== handleOf(a).toLowerCase(); })) break;
      el = up;
    }
    return el;
  }
  function collect() {
    const per = linksByHandle();
    const rows = new Set([...per].filter(([, links]) => isRow(links)).map(([low]) => low));
    for (const [low, links] of per) {
      if (!rows.has(low) || info[low]) continue;
      const at = links.find((a) => /^@[A-Za-z0-9_]{1,15}$/.test((a.innerText || '').trim()));
      const h = at ? at.innerText.trim().slice(1) : handleOf(links[0]);
      const named = links.find((a) => { const t = (a.innerText || '').trim(); return t && !t.startsWith('@'); });
      const name = named ? named.innerText.trim().split('\n')[0] : '';
      const lines = ((card(links[0], rows).innerText) || '').split('\n').map((x) => x.trim()).filter(Boolean);
      const skip = new Set([name, '@' + h, 'Follow', 'Following', 'Follows you', 'Unfollow', 'Pending']);
      info[low] = { name, bio: lines.filter((x) => !skip.has(x) && !/^Click to (?:Un)?follow/i.test(x)).join(' ').slice(0, 400) };
      order.push(h);
    }
  }
  const gone = () => /(?:account|page) doesn.t exist|account (?:is )?suspended/i.test(text());
  for (let i = 0; i < 24; i++) {
    collect();
    if (order.length) break;
    if (gone()) return { kind: 'missing' };
    if (/these (?:posts|posts and replies) are protected|only approved followers/i.test(text())) return { kind: 'protected' };
    if (/rate limit|try again later/i.test(text())) return { kind: 'rate-limited' };
    if (/\/i\/flow\/login|\/login/.test(location.pathname)) return { kind: 'login' };
    await wait(500);
  }
  // The first rows render before the rest: let the list settle, then scroll for more.
  for (let i = 0, stable = 0; i < 6 && stable < 2; i++) {
    const before = order.length;
    await wait(500);
    collect();
    stable = order.length === before ? stable + 1 : 0;
  }
  for (let round = 0, idle = 0; round < 15 && order.length < LIMIT && idle < 2; round++) {
    const before = order.length;
    window.scrollTo(0, document.documentElement.scrollHeight);
    await wait(1200);
    collect();
    idle = order.length === before ? idle + 1 : 0;
  }
  return { kind: 'ok', rows: order.slice(0, LIMIT).map((h) => ({ screen_name: h, ...info[h.toLowerCase()] })) };
})()
"""

_TRENDING_JS = r"""
(async () => {
  const LIMIT = __LIMIT__;
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const trendLinks = () => [...document.querySelectorAll('a[href*="/search?q="]')].filter((a) => /[?&]src=trend_click/.test(a.getAttribute('href') || ''));
  for (let i = 0; i < 24 && !trendLinks().length; i++) {
    if (/\/i\/flow\/login|\/login/.test(location.pathname)) return { kind: 'login' };
    await wait(500);
  }
  const rows = [], seen = new Set();
  for (const a of trendLinks()) {
    let url;
    try { url = new URL(a.getAttribute('href'), location.origin); } catch (e) { continue; }
    const topic = (url.searchParams.get('q') || '').trim();
    if (!topic || seen.has(topic.toLowerCase())) continue;
    seen.add(topic.toLowerCase());
    let el = a;
    for (let i = 0; i < 6 && el.parentElement; i++) {
      const up = el.parentElement;
      if (up.querySelectorAll('a[href*="src=trend_click"], a[href*="src=promoted_trend_click"]').length > 1) break;
      el = up;
    }
    const plain = topic.replace(/^"(.*)"$/, '$1');
    const lines = ((el.innerText) || '').split('\n').map((x) => x.trim()).filter((x) => x && x !== plain && x !== topic && !/^\d+$/.test(x) && x !== '·');
    rows.push({ topic: plain, query: topic, rank: rows.length + 1, context: lines.slice(0, 3).join(' · ') });
    if (rows.length >= LIMIT) break;
  }
  return { kind: 'ok', rows };
})()
"""
#: `search --sort` → OpenCLI `--product` (X's Top / Latest tabs).
SEARCH_SORT = {"top": "top", "latest": "live"}
SEARCH_HAS = ("media", "images", "videos", "links", "replies")
SEARCH_EXCLUDE = ("replies", "retweets", "media", "links")
_TOP_HELP = "keep the N most engaging of the fetched posts (likes, reposts, replies, bookmarks, views); 0 = off"


def _x(args, timeout: float) -> list:
    args = list(args)
    if not args or args[0] not in READ_COMMANDS:  # read-only guard; never reached by a declared action
        raise ReachError(BAD_INPUT, f"twitter {args[0] if args else ''} is not a read action")
    items = opencli_items(opencli_call("twitter", args, timeout=timeout, login_hint=_TWITTER_LOGIN_HINT))
    if not items:
        raise ReachError(UPSTREAM_BROKEN, "OpenCLI finished but returned no items")
    return items


#: First path segments of X's own pages, never account handles.
_NAV_PATHS = frozenset({"explore", "notifications", "messages", "bookmarks", "jobs", "communities", "premium",
                        "verified-orgs", "settings", "compose", "grok", "lists", "tos", "privacy", "about",
                        "download", "chat", "calls", "history", "follow"})


def _page_rows(result, what: str) -> list:
    """Rows of a page script result, or the error the page showed."""
    kind = result.get("kind") if isinstance(result, dict) else None
    if kind == "login":
        raise ReachError(NEED_LOGIN, f"X sent the {what} to its login page", hint=_TWITTER_LOGIN_HINT)
    if kind == "rate-limited":
        raise ReachError(RATE_LIMITED, f"X rate limited the {what}")
    rows = [r for r in (result.get("rows") if kind == "ok" else None) or [] if isinstance(r, dict)]
    if not rows:
        raise ContentError(UPSTREAM_BROKEN, f"The X {what} loaded but showed nothing readable")
    return rows


def _account_item(row: dict) -> dict:
    handle = str(row.get("screen_name") or "")
    name = str(row.get("name") or "").strip() or handle
    bio = str(row.get("bio") or "").strip()
    return make_item(title=name, url=f"https://x.com/{handle}", author=handle,
                     text=f"{name} (@{handle})" + (f"\n{bio}" if bio else ""), raw=row)


#: Posts X returns per TweetDetail page, roughly (30–40 seen); sizes thread reads.
_THREAD_PAGE_POSTS = 25


def _thread_pages(limit: int) -> int:
    """TweetDetail pages to read for `limit` posts: OpenCLI's adapter always reads up to 5."""
    return max(1, min(5, -(-int(limit) // _THREAD_PAGE_POSTS)))


#: What the warm-tab runner answers for a TweetDetail page past the wanted
#: number: a page with no posts and no cursor, which ends the adapter's loop
#: whether or not it already has posts.
_NO_MORE_PAGES = {"data": {}}


def _thread_rows(tweet_id: str, *, limit: int, top: int, pages: int, timeout: float) -> tuple:
    """(rows, answered) of OpenCLI's `twitter thread`, on the warm X tab, stopping after `pages` TweetDetail pages.

    `answered` is True when the rows are X's own signed-in answer, so a missing
    post really is missing; the CLI path cannot tell that from a broken read.
    The warm-tab runner refuses any adapter OpenCLI does not mark as a read command.
    """
    if opencli_adapter_available("twitter", "thread"):
        data = opencli_warm_adapter("twitter", "thread", {"tweet-id": tweet_id, "limit": limit, "top-by-engagement": top},
                                    timeout=timeout, login_hint=_TWITTER_LOGIN_HINT,
                                    stop=("/TweetDetail", pages, _NO_MORE_PAGES))
        return opencli_items(data), True
    return opencli_items(opencli_call("twitter", _top(["thread", tweet_id, "--limit", str(limit)], top),
                                      timeout=timeout, login_hint=_TWITTER_LOGIN_HINT)), False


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


def _article_target(target: str) -> Optional[str]:
    """What `opencli twitter article` takes: the post id, or an /i/article/<id> link it resolves itself."""
    target = str(target).strip()
    tweet_id = _status_id(target)
    if tweet_id is not None:
        return tweet_id
    if not host_matches(target, "x.com", "twitter.com"):
        return None
    try:
        match = _ARTICLE_PATH.match(urlsplit(target).path)
    except ValueError:
        return None
    return f"https://x.com/i/article/{match.group(1)}" if match else None


def _article_rows(arg: str, timeout: float) -> list:
    """OpenCLI's `twitter article` rows; on the warm X tab it skips the adapter's page load and 3 s wait."""
    if opencli_adapter_available("twitter", "article"):
        # A post id: the adapter loads x.com/i/status/<id> only for cookies, which the warm
        # tab has. An /i/article/ link still loads its page, to find the post id there.
        rows = opencli_items(opencli_warm_adapter("twitter", "article", {"tweet-id": arg}, timeout=timeout,
                                                  login_hint=_TWITTER_LOGIN_HINT,
                                                  skip_goto=r"^https://x\.com/i/status/\d+$"))
        if not rows:
            raise ReachError(UPSTREAM_BROKEN, "OpenCLI finished but returned no items")
        return rows
    return _x(["article", arg], timeout)


def _article_item(item: dict) -> dict:
    """An Article row with its post's publication time, which the article reader does not return."""
    published = _iso(item.get("published_at")) or _post_time(_status_id(str(item.get("url") or "")))
    return {**item, "published_at": published}


def _list_id(target: str) -> Optional[str]:
    """The numeric id of a list link (x.com/i/lists/<id>) or a bare id."""
    target = str(target).strip()
    if target.isdigit() and len(target) <= 25:
        return target
    if not host_matches(target, "x.com", "twitter.com"):
        return None
    try:
        match = _LIST_PATH.match(urlsplit(target).path)
    except ValueError:
        return None
    return match.group(1) if match else None


def _handle(target: str) -> Optional[str]:
    """A handle from "@name", "name" or an x.com/<name> profile link."""
    target = str(target).strip()
    if host_matches(target, "x.com", "twitter.com"):
        try:
            parts = [p for p in urlsplit(target).path.split("/") if p]
        except ValueError:
            return None
        target = parts[0] if len(parts) == 1 else ""
    target = target.lstrip("@")
    return target if _HANDLE.fullmatch(target) and target.lower() not in _NOT_HANDLES else None


def _post_item(item: dict) -> dict:
    """One post like `read` returns it: author handle, x.com/<handle>/status/<id> url, ISO time.

    Engagement counts (likes, retweets, replies, views) stay in raw.
    """
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    author = raw.get("author") if isinstance(raw.get("author"), str) else item.get("author")
    author = str(author or "").strip().lstrip("@")
    tweet_id = str(raw.get("id") or "")
    url = item.get("url")
    if _HANDLE.fullmatch(author) and tweet_id.isdigit():
        url = f"https://x.com/{author}/status/{tweet_id}"  # search rows link to /i/status/<id>
    return {**item, "title": None, "url": url, "author": author or None,
            "published_at": _iso(item.get("published_at")) or _post_time(tweet_id)}


def _top(args: list, top: int) -> list:
    return args + ["--top-by-engagement", str(top)] if top else args


#: X post ids are snowflakes: milliseconds since this epoch in the top 42 bits.
_X_EPOCH_MS = 1288834974657


def _post_time(post_id) -> Optional[str]:
    """When an X post was published, from its id (posts since late 2010), else None."""
    try:
        ms = (int(post_id) >> 22) + _X_EPOCH_MS
    except (TypeError, ValueError):
        return None
    if int(post_id) < 30_000_000_000_000_000:  # a pre-snowflake id carries no time
        return None
    return _dt.datetime.fromtimestamp(ms / 1000, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: A post whose whole text is t.co links: on X that is how a post carrying an Article reads.
_LINKS_ONLY = re.compile(r"\s*(?:https://t\.co/\w+\s*)+")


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
    joined = _iso(raw.get("created_at"))
    for label, value in (("Location", raw.get("location")), ("Website", raw.get("url")), ("Joined", joined)):
        if value:
            lines.append(f"{label}: {value}")
    counts = [f"{label}: {_count(raw[key])}" for label, key in
              (("Followers", "followers"), ("Following", "following"), ("Posts", "tweets"), ("Likes", "likes"))
              if raw.get(key) not in (None, "")]
    if counts:
        lines.append(" · ".join(counts))
    return {**item, "title": name, "url": f"https://x.com/{handle}", "author": handle, "text": "\n".join(lines),
            "published_at": joined or None}


def _may_carry_article(row: dict) -> bool:
    """A post that is only t.co links with no media, card or quote: how one carrying an X Article reads."""
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
    text = str(raw.get("text") or row.get("text") or "")
    no_extras = not raw.get("quoted_tweet") and not raw.get("card") and str(raw.get("has_media")).lower() != "true"
    return bool(text) and bool(_LINKS_ONLY.fullmatch(text)) and no_extras


def _with_article(item: dict, tweet_id: str, timeout: float) -> dict:
    """The post with its X Article's title and Markdown text, when it carries one."""
    try:
        rows = _article_rows(tweet_id, timeout)
    except ReachError:
        return item  # a plain link post: the post as it is
    article = rows[0] if rows else {}
    content = str((article.get("raw") or {}).get("content") or article.get("text") or "")
    title = article.get("title")
    if not content or title == "(Note Tweet)":
        return item
    raw = {**(item.get("raw") or {}), "article_title": title, "post_text": item.get("text")}
    return {**item, "title": title or None, "text": content, "raw": raw}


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
            "Search posts. Raw X operators in the query (\"exact phrase\", OR, -word, lang:en, "
            "since:YYYY-MM-DD, until:, from:, min_faves:) pass through unchanged. --sort/--from/--has/"
            "--exclude/--top apply on X itself; a public-web result (backend public-web) ignores them",
            (
                Param("query", "what to search for"),
                Param("limit", f"max results (1-{LIMITS['search']})", required=False, type=int, default=5),
                Param("sort", "top (default) or latest", required=False, default="top"),
                Param("from", "only posts by this handle", required=False),
                Param("has", "only posts with: " + "|".join(SEARCH_HAS), required=False),
                Param("exclude", "leave out: " + "|".join(SEARCH_EXCLUDE), required=False),
                Param("top", _TOP_HELP, required=False, type=int, default=0),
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
                Param("limit", f"max tweets (1-{LIMITS['tweets']})", required=False, type=int, default=5),
                Param("top", _TOP_HELP, required=False, type=int, default=0),
            ),
            (("opencli", "_opencli_tweets"),),
        ),
        Action(
            "thread",
            "A tweet with its replies",
            (
                Param("target", "tweet id or link"),
                Param("limit", f"max posts in the thread (1-{LIMITS['thread']})", required=False, type=int, default=50),
                Param("top", _TOP_HELP, required=False, type=int, default=0),
            ),
            (("opencli", "_opencli_thread"),),
        ),
        Action(
            "article",
            "Read a long-form X Article as Markdown: title, author, full text (login)",
            (Param("target", "post link or id that carries the Article, or an x.com/i/article/<id> link"),),
            (("opencli", "_opencli_article"),),
            timeout=60,
        ),
        Action(
            "trending",
            "Trending topics on X for the logged-in account's region (login)",
            (Param("limit", f"max topics (1-{LIMITS['trending']})", required=False, type=int, default=10),),
            (("opencli", "_opencli_trending"),),
            timeout=60,
        ),
        Action(
            "list",
            "Recent posts from an X list timeline (login)",
            (
                Param("target", "list id or x.com/i/lists/<id> link"),
                Param("limit", f"max posts (1-{LIMITS['list']})", required=False, type=int, default=10),
            ),
            (("opencli", "_opencli_list"),),
            timeout=60,
        ),
        Action(
            "followers",
            "Accounts that follow a user: handle, name, bio (login)",
            (
                Param("username", "handle without @ (or an x.com/<handle> link)"),
                Param("limit", f"max accounts (1-{LIMITS['followers']})", required=False, type=int, default=5),
            ),
            (("opencli", "_opencli_followers"),),
            timeout=60,
        ),
        Action(
            "following",
            "Accounts a user follows: handle, name, bio, follower count (login)",
            (
                Param("username", "handle without @ (or an x.com/<handle> link)"),
                Param("limit", f"max accounts (1-{LIMITS['following']})", required=False, type=int, default=5),
            ),
            (("opencli", "_opencli_following"),),
            timeout=60,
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
        if action == "article" and _article_target(params["target"]) is None:
            raise ReachError(BAD_INPUT, "target must be a post link or id carrying an X Article, "
                                        "or an x.com/i/article/<id> link")
        if action == "list" and _list_id(params["target"]) is None:
            raise ReachError(BAD_INPUT, "target must be a list id or an x.com/i/lists/<id> link")
        if action in ("profile", "tweets", "followers", "following"):
            handle = _handle(params["username"])
            if handle is None:
                raise ReachError(BAD_INPUT, "username must be an X handle (letters, digits, _; up to 15)")
            params["username"] = handle
        if action in LIMITS and params.get("limit", 1) > LIMITS[action]:
            raise ReachError(BAD_INPUT, f"limit must be at most {LIMITS[action]} for twitter {action}")
        if params.get("top", 0) < 0:
            raise ReachError(BAD_INPUT, "top must be 0 (off) or a positive number")
        if action == "search":
            if params["sort"] not in SEARCH_SORT:
                raise ReachError(BAD_INPUT, "sort must be top or latest")
            for name, choices in (("has", SEARCH_HAS), ("exclude", SEARCH_EXCLUDE)):
                if params.get(name) is not None and params[name] not in choices:
                    raise ReachError(BAD_INPUT, f"{name} must be one of: {', '.join(choices)}")
            if params.get("from") is not None:
                handle = _handle(params["from"])
                if handle is None:
                    raise ReachError(BAD_INPUT, "from must be an X handle (letters, digits, _; up to 15)")
                params["from"] = handle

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

    def _opencli_search(self, *, query: str, limit: int, timeout: float, sort: str = "top", top: int = 0,
                        **filters) -> list:
        # The query goes through as one argument, so X operators in it reach X unchanged. A query
        # that starts with "-" (X's exclusion operator) would be read as an OpenCLI flag; a leading
        # space keeps it positional, and OpenCLI trims it before searching.
        if query.startswith("-"):
            query = " " + query
        args = ["search", query, "--limit", str(limit), "--product", SEARCH_SORT.get(sort, "top")]
        for name in ("from", "has", "exclude"):
            if filters.get(name):
                args += [f"--{name}", str(filters[name])]
        return [_post_item(item) for item in _x(_top(args, top), timeout)[:limit]]

    def _opencli_read(self, *, target: str, timeout: float) -> list:
        tweet_id = _status_id(target)
        if tweet_id is None:
            raise ReachError(BAD_INPUT, "target must be an x.com/twitter.com post link or a post id")
        # `thread` returns the conversation: parents first, then the post, then replies.
        # The post is always on the first TweetDetail page, so one page is enough.
        rows, answered = _thread_rows(tweet_id, limit=50, top=0, pages=1, timeout=timeout)
        post = next((row for row in rows if str((row.get("raw") or {}).get("id")) == tweet_id), None)
        if post is None and answered:
            # X's signed-in answer has an empty entry for this id: deleted, from a
            # protected or suspended account, or never posted.
            raise ReachError(NOT_FOUND, f"X has no visible post with id {tweet_id}: it was deleted, "
                                        "is from a protected or suspended account, or never existed")
        if post is None:
            # The CLI answered without this post. That says nothing about the tool's
            # health, so it is not paused; the checked public page then decides
            # between "not found" and readable.
            raise ContentError(UPSTREAM_BROKEN, f"X returned no post with id {tweet_id}")
        item = _post_item(post)
        return [_with_article(item, tweet_id, timeout) if _may_carry_article(post) else item]

    def _opencli_profile(self, *, username: str, timeout: float) -> list:
        return [_profile_item(item) for item in _x(["profile", username.lstrip("@")], timeout)[:1]]

    def _opencli_tweets(self, *, username: str, limit: int, timeout: float, top: int = 0) -> list:
        # --page-delay only applies between timeline pages: 1 s instead of upstream's 2 s
        # when a large limit needs more than one page; a single page never waits.
        args = ["tweets", username.lstrip("@"), "--limit", str(limit), "--page-delay", "1"]
        return [_post_item(item) for item in _x(_top(args, top), timeout)[:limit]]

    def _opencli_thread(self, *, target: str, timeout: float, limit: int = 50, top: int = 0) -> list:
        tweet_id = _status_id(target) or str(target).rstrip("/").split("/")[-1].split("?")[0]
        rows, answered = _thread_rows(tweet_id, limit=limit, top=top, pages=_thread_pages(limit), timeout=timeout)
        if not rows and answered:
            raise ReachError(NOT_FOUND, f"X has no visible post with id {tweet_id}")
        if not rows:
            raise ReachError(UPSTREAM_BROKEN, "OpenCLI finished but returned no items")
        return [_post_item(item) for item in rows[:limit]]

    def _opencli_article(self, *, target: str, timeout: float) -> list:
        arg = _article_target(target)
        if arg is None:
            raise ReachError(BAD_INPUT, "target must be a post link or id carrying an X Article")
        # Rows: title, author, content (Markdown), url. A long post without an
        # Article comes back as title "(Note Tweet)" with its full text.
        return [_article_item(item) for item in _article_rows(arg, timeout)[:1]]

    def _opencli_trending(self, *, limit: int, timeout: float) -> list:
        if opencli_page_api_available():
            result = opencli_page_eval("twitter", "https://x.com/explore/tabs/trending",
                                       _TRENDING_JS.replace("__LIMIT__", json.dumps(limit)),
                                       timeout=timeout, login_hint=_TWITTER_LOGIN_HINT)
            rows = _page_rows(result, "trending page")
            return [make_item(title=r["topic"], url="https://x.com/search?q=" + quote(str(r.get("query") or r["topic"]), safe=""),
                              text=r.get("context") or None, raw=r) for r in rows[:limit]]
        items = []
        for item in _x(["trending", "--limit", str(limit)], timeout)[:limit]:
            raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
            topic = str(raw.get("topic") or "").strip()
            if not topic:
                continue
            items.append({**item, "title": topic, "text": raw.get("category") or None,
                          "url": "https://x.com/search?q=" + quote(topic, safe="")})
        return items

    def _opencli_list(self, *, target: str, limit: int, timeout: float) -> list:
        list_id = _list_id(target)
        if list_id is None:
            raise ReachError(BAD_INPUT, "target must be a list id or an x.com/i/lists/<id> link")
        return [_post_item(item) for item in _x(["list-tweets", list_id, "--limit", str(limit)], timeout)[:limit]]

    def _accounts(self, command: str, username: str, limit: int, timeout: float) -> list:
        handle = _handle(username)
        if handle is None:
            raise ReachError(BAD_INPUT, "username must be an X handle")
        if opencli_page_api_available():
            script = (_ACCOUNTS_JS.replace("__LIMIT__", json.dumps(limit)).replace("__TARGET__", json.dumps(handle))
                      .replace("__RESERVED__", json.dumps(sorted(_NOT_HANDLES | _NAV_PATHS))))
            result = opencli_page_eval("twitter", f"https://x.com/{handle}/{command}", script,
                                       timeout=timeout, login_hint=_TWITTER_LOGIN_HINT)
            if isinstance(result, dict) and result.get("kind") == "missing":
                raise ReachError(NOT_FOUND, f"X account @{handle} does not exist or is suspended")
            if isinstance(result, dict) and result.get("kind") == "protected":
                raise ReachError(NOT_FOUND, f"@{handle} is protected: its {command} list is not visible to this account")
            rows = _page_rows(result, f"{command} page")
            return [_account_item(r) for r in rows[:limit]]
        # The handle is always given: without it upstream lists the logged-in account's own.
        return [_profile_item(item) for item in _x([command, handle, "--limit", str(limit)], timeout)[:limit]]

    def _opencli_followers(self, *, username: str, limit: int, timeout: float) -> list:
        return self._accounts("followers", username, limit, timeout)

    def _opencli_following(self, *, username: str, limit: int, timeout: float) -> list:
        return self._accounts("following", username, limit, timeout)
