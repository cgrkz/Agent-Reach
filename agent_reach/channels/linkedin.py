"""LinkedIn jobs, profiles, companies and posts through upstream OpenCLI in the shared Reach browser.

Read-only by design: only the OpenCLI [read] commands in READ_COMMANDS are ever
run. Connection requests, messaging, inbox, connections, invitations and
analytics commands are not exposed.
"""
import re
from typing import Optional
from urllib.parse import unquote, urlsplit

from agent_reach.backends.opencli import opencli_page_api_available, opencli_page_eval
from agent_reach.runtime.result import (
    BAD_INPUT,
    NEED_LOGIN,
    NOT_FOUND,
    RATE_LIMITED,
    UPSTREAM_BROKEN,
    ReachError,
    make_item,
    unix_to_iso,
)
from agent_reach.utils.url import host_matches

from ._opencli_site import OpenCLISiteChannel
from .base import Action, Param

#: Every `opencli linkedin <command>` this channel can run; all are [read] in OpenCLI 2.1.0.
READ_COMMANDS = frozenset({"search", "job-detail", "profile-read", "posts", "company", "people-search", "timeline"})

#: OpenCLI's own upper bounds; people search also counts against LinkedIn's monthly limit.
PEOPLE_MAX = 10
POSTS_MAX = FEED_MAX = 100

_JOB_PATH = re.compile(r"/jobs/view/(?:[^/]+-)?([0-9]+)/?")
_PROFILE_PATH = re.compile(r"/in/([^/?#]+)/?")
_COMPANY_PATH = re.compile(r"/company/([^/?#]+)(?:/about)?/?")
#: Post links: /posts/<author>_<words>-activity-<id>-<code> and /feed/update/urn:li:activity:<id>/
#: (also ugcPost and share ids).
_POST_PATH = re.compile(r"/posts/[^/]+?-(activity|ugcPost|share)-([0-9]{15,22})(?:-[^/]*)?/?")
_UPDATE_PATH = re.compile(r"/feed/update/urn:li:(activity|ugcPost|share):([0-9]{15,22})/?")
#: A public profile handle or company universal name (percent-encoded non-ASCII allowed).
_SLUG = re.compile(r"[A-Za-z0-9%_][A-Za-z0-9%_.-]{0,199}")

_PEOPLE_HELP = ("Search LinkedIn people by keywords (name, title, company, city). Each call counts "
                "against LinkedIn's monthly commercial-use limit on people search: keep limit small "
                f"(max {PEOPLE_MAX}) and search only when a person must be found")


def _url(target: str) -> str:
    target = str(target).strip()
    if "://" not in target and "/" in target:
        target = "https://" + target  # "linkedin.com/in/x" without a scheme
    return target


def _path(target: str, what: str) -> str:
    if not host_matches(target, "linkedin.com"):
        raise ReachError(BAD_INPUT, f"Expected a linkedin.com {what} URL")
    return urlsplit(target).path


def _slug(value: str, what: str) -> str:
    if not _SLUG.fullmatch(value):
        raise ReachError(BAD_INPUT, f"Unexpected characters in the LinkedIn {what}: {value!r} "
                                    "(to find someone by name, use `linkedin people`)")
    return value


def job_url(target: str) -> str:
    """https://www.linkedin.com/jobs/view/<id> for a job link on any LinkedIn host."""
    match = _JOB_PATH.fullmatch(_path(_url(target), "job"))
    if not match:
        raise ReachError(BAD_INPUT, "Expected a LinkedIn /jobs/view/<job-id> URL")
    # Public indexes use regional hosts and title slugs; upstream accepts IDs.
    return "https://www.linkedin.com/jobs/view/" + match.group(1)


def profile_url(target: str) -> str:
    """https://www.linkedin.com/in/<handle>/ for a profile link or a bare handle."""
    target = _url(target)
    if "/" not in target:
        return f"https://www.linkedin.com/in/{_slug(target.lstrip('@'), 'profile handle')}/"
    match = _PROFILE_PATH.fullmatch(_path(target, "profile"))
    if not match:
        raise ReachError(BAD_INPUT, "Expected a LinkedIn /in/<handle>/ profile URL or handle")
    return f"https://www.linkedin.com/in/{_slug(match.group(1), 'profile handle')}/"


def company_url(target: str) -> str:
    """https://www.linkedin.com/company/<name>/ for a company link or universal name."""
    target = _url(target)
    if "/" not in target:
        return f"https://www.linkedin.com/company/{_slug(target, 'company name')}/"
    match = _COMPANY_PATH.fullmatch(_path(target, "company"))
    if not match:
        raise ReachError(BAD_INPUT, "Expected a LinkedIn /company/<name>/ URL or company name")
    return f"https://www.linkedin.com/company/{_slug(match.group(1), 'company name')}/"


def post_url(target: str) -> str:
    """https://www.linkedin.com/feed/update/urn:li:<kind>:<id>/ for a LinkedIn post link."""
    match = _post_match(_url(target))
    if not match:
        raise ReachError(BAD_INPUT, "Expected a LinkedIn post URL (/posts/... or /feed/update/urn:li:activity:<id>/)")
    return f"https://www.linkedin.com/feed/update/urn:li:{match.group(1)}:{match.group(2)}/"


def _post_match(url: str):
    path = unquote(_path(url, "post"))
    return _UPDATE_PATH.fullmatch(path) or _POST_PATH.fullmatch(path)


def post_time(post_id: str) -> Optional[str]:
    """When a LinkedIn post was published: its id carries the time in milliseconds in its top 41 bits."""
    try:
        ms = int(post_id) >> 22
    except (TypeError, ValueError):
        return None
    # 2008..2100: anything else is not a timestamped id.
    return unix_to_iso(ms // 1000) if 1_199_145_600_000 <= ms <= 4_102_444_800_000 else None


#: Pages `read` covers, each with the canonical URL to open.
_READ_PAGES = {"job": job_url, "profile": profile_url, "company": company_url, "post": post_url}

# Reads one post from its page in the signed-in browser. LinkedIn's markup has no
# stable class names; the post card is the section under the "Feed post"
# heading (or around the first post text box), the text is in
# [data-testid=expandable-text-box] and the author is the card's first profile
# or company link. Read-only: it only looks at the page.
_POST_JS = r"""
(async () => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const inComment = (el) => !!el.closest('[id^="replaceableComment"], [componentkey^="replaceableComment"], article.comments-comment-entity');
  const authorLinks = (root) => [...root.querySelectorAll('a[href*="/in/"], a[href*="/company/"]')];
  function findCard() {
    const heading = [...document.querySelectorAll('h2')].find((h) => /^feed post$/i.test(h.innerText.trim()));
    let card = heading && heading.parentElement;
    while (card && card !== document.body && (card.innerText || '').length < 80) card = card.parentElement;
    if (card && card !== document.body) return card;
    const box = [...document.querySelectorAll('[data-testid="expandable-text-box"]')].find((b) => !inComment(b));
    card = box && box.parentElement;
    while (card && card !== document.body && !authorLinks(card).length) card = card.parentElement;
    return card && card !== document.body ? card : null;
  }
  const deadline = Date.now() + 8000;
  let card = null, seen = 0;
  for (;;) {
    if (/^\/(?:login|authwall|checkpoint|uas\/login|signup)/.test(location.pathname)) return { kind: 'login' };
    const headings = [...document.querySelectorAll('h1, h2')].map((h) => h.innerText.trim());
    if (headings.some((t) => /^(?:post not found|this post (?:was deleted|is unavailable|cannot be displayed)|page not found)/i.test(t)))
      return { kind: 'not-found' };
    card = findCard();
    const body = (document.body && document.body.innerText) || '';
    if (!card && /too many requests|you.ve reached the (?:weekly|commercial use) limit/i.test(body)) return { kind: 'rate-limited' };
    if (card && !seen) seen = Date.now();
    // Text loads a moment after the card; a post without text has no box at all.
    if (card && (card.querySelector('[data-testid="expandable-text-box"]') || Date.now() - seen > 2000)) break;
    if (Date.now() > deadline) break;
    await sleep(300);
  }
  if (!card) return { kind: 'malformed', title: document.title };
  const clean = (t) => String(t || '').replace(/[ \t]+\n/g, '\n').replace(/\s*…\s*more\s*$/i, '').trim();
  const boxes = [...card.querySelectorAll('[data-testid="expandable-text-box"]')].filter((b) => !inComment(b));
  const link = authorLinks(card).find((a) => (a.innerText || '').trim()) || authorLinks(card)[0];
  const name = link ? ((link.innerText || '').trim() || (link.getAttribute('aria-label') || '')).split(/\s*[•·]\s*|\n/)[0]
    .replace(/\s+Verified(?: Profile)?$/i, '').trim() : '';
  const href = link ? new URL(link.getAttribute('href'), location.origin) : null;
  const lines = (card.innerText || '').split('\n').map((l) => l.trim()).filter(Boolean);
  const at = lines.indexOf(name);
  let headline = '';
  for (const line of lines.slice(at + 1, at + 5)) {
    if (/^[•·]|^follow$|^\d+\s*(?:s|m|h|d|w|mo|yr|y)\b/i.test(line)) continue;
    headline = line; break;
  }
  const text = (card.innerText || '').replace(/ /g, ' ');
  const count = (re) => { const m = text.match(re); return m ? m[1] : ''; };
  return {
    kind: 'ok', author: name, author_url: href ? href.origin + href.pathname : '', headline,
    text: boxes[0] ? clean(boxes[0].innerText) : '', reshared_text: boxes[1] ? clean(boxes[1].innerText) : '',
    reactions: count(/and ([\d,.]+[KkMm]?) others/) || count(/([\d,.]+[KkMm]?)\s+reactions?\b/),
    comments: count(/([\d,.]+[KkMm]?)\s+comments?\b/), reposts: count(/([\d,.]+[KkMm]?)\s+reposts?\b/),
  };
})()
"""


def _read_kind(target: str) -> Optional[str]:
    """Which page `read` covers for this link: job, profile, company, or None."""
    if "/" not in _url(target):
        return None  # a bare word is a handle or a name, not a link
    for kind, parse in _READ_PAGES.items():
        try:
            parse(target)
        except (ReachError, ValueError):
            continue
        return kind
    return None


def _handle(url: str) -> Optional[str]:
    match = _PROFILE_PATH.search(urlsplit(str(url or "")).path)
    return match.group(1) if match else None


def _lines(*pairs) -> str:
    return "\n".join(f"{label}: {value}" if label else str(value) for label, value in pairs if value not in (None, ""))


def _profile_item(item: dict, requested: str) -> dict:
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    url = raw.get("profile_url") or requested
    text = _lines(("", raw.get("headline")), ("Location", raw.get("location")), ("About", raw.get("about")),
                  ("Skills", raw.get("about_skills")), ("Experience", raw.get("experience")),
                  ("Education", raw.get("education")), ("Services", raw.get("services")),
                  ("Featured", raw.get("featured")))
    return {**item, "title": raw.get("name") or item.get("title"), "url": url,
            "author": _handle(url) or _handle(requested), "text": text or None}


def _company_item(item: dict, requested: str) -> dict:
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    followers = raw.get("followers")
    text = _lines(("Industry", raw.get("industry")), ("Size", raw.get("size")),
                  ("Headquarters", raw.get("headquarters")), ("Founded", raw.get("founded")),
                  ("Website", raw.get("website")), ("Specialties", raw.get("specialties")),
                  ("Followers", f"{followers:,}" if isinstance(followers, int) and followers else None),
                  ("About", raw.get("about")))
    return {**item, "title": raw.get("name") or item.get("title"), "url": raw.get("url") or requested,
            "author": None, "text": text or None}


def _person_item(item: dict) -> dict:
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    url = raw.get("profile_url") or item.get("url")
    return {**item, "title": raw.get("name") or item.get("title"), "url": url, "author": _handle(url),
            "text": _lines(("", raw.get("headline")), ("Location", raw.get("location"))) or None}


def _job_item(item: dict) -> dict:
    """A job search result: company as author, listing date as published_at, the summary as text."""
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    listed = str(raw.get("listed") or "").strip()
    return {**item, "author": raw.get("company") or item.get("author"),
            "published_at": listed if re.fullmatch(r"\d{4}-\d\d-\d\d", listed) else item.get("published_at"),
            "text": _lines(("", raw.get("company")), ("Location", raw.get("location")), ("Salary", raw.get("salary")),
                           ("Listed", listed)) or item.get("text")}


def _post_item(item: dict) -> dict:
    """A post from a profile's activity page or the home feed; engagement counts stay in raw."""
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    # LinkedIn shows relative ages ("3d", "2w"); they are passed on unchanged.
    return {**item, "title": None, "text": raw.get("body") or raw.get("text") or item.get("text"),
            "published_at": raw.get("posted_at") or item.get("published_at")}


class LinkedInChannel(OpenCLISiteChannel):
    name = site = "linkedin"
    description = "LinkedIn 职位、个人主页、公司页、帖子与人脉搜索"
    domains = ("linkedin.com",)
    login_hint = "linkedin.com"
    login_url = "https://www.linkedin.com/login"
    login_cookie = "li_at"
    level = "optional"
    actions = (
        Action("jobs", "Search LinkedIn jobs", (
            Param("query", "job keywords"), Param("location", "city or country", required=False),
            Param("limit", "max results", required=False, type=int, default=5)),
            (("opencli", "_jobs"),), live_test={"query": "python", "limit": 2}, timeout=120,
            public_web=("linkedin.com/jobs/view/",)),
        Action("read", "Read a LinkedIn link: a job (/jobs/view/), a profile (/in/), a company page (/company/) "
                       "or a post (/posts/, /feed/update/)",
               (Param("target", "full LinkedIn job, profile, company or post URL"),),
               (("opencli", "_read"),), timeout=90,
               public_web=("linkedin.com/jobs/view/", "linkedin.com/in/", "linkedin.com/company/",
                           "linkedin.com/posts/", "linkedin.com/feed/update/")),
        Action("profile", "A person's profile: headline, location, About, experience, education (login)",
               (Param("target", "profile URL (linkedin.com/in/<handle>) or the handle"),),
               (("opencli", "_profile"),), timeout=90),
        Action("posts", "A person's recent posts with reactions, comments and reposts (login)", (
            Param("target", "profile URL (linkedin.com/in/<handle>) or the handle"),
            Param("limit", f"max posts (1-{POSTS_MAX})", required=False, type=int, default=5)),
            (("opencli", "_posts"),), timeout=120),
        Action("company", "A company page: industry, size, HQ, founded, website, followers, About (login)",
               (Param("target", "company URL (linkedin.com/company/<name>) or the name"),),
               (("opencli", "_company"),), timeout=90),
        Action("people", _PEOPLE_HELP + " (login)", (
            Param("query", "people search keywords"),
            Param("limit", f"max people (1-{PEOPLE_MAX})", required=False, type=int, default=3)),
            (("opencli", "_people"),), timeout=90),
        Action("feed", "The logged-in user's LinkedIn home feed (login)", (
            Param("limit", f"max posts (1-{FEED_MAX})", required=False, type=int, default=10),),
            (("opencli", "_feed"),), timeout=120),
    )

    def _run(self, command: str, args, timeout: float) -> list:
        if command not in READ_COMMANDS:  # read-only guard; never reached by a declared action
            raise ReachError(BAD_INPUT, f"linkedin {command} is not a read action")
        return self._opencli([command, *args], timeout)

    def _jobs(self, *, query, location, limit, timeout):
        args = [query, "--limit", str(limit)]
        if location:
            args += ["--location", location]
        return [_job_item(item) for item in self._run("search", args, timeout)[:limit]]

    def health_key(self, action, params):
        # `read` runs a different OpenCLI command per page kind: a broken job
        # reader must not pause profile and company reads.
        if action == "read":
            kind = _read_kind(str(params.get("target", "")))
            if kind:
                return f"read:{kind}"
        return action

    def reads(self, url):
        # `read` covers job, profile, company and post pages; articles and everything
        # else go to the Web reader, whose content checks reject 404 and sign-up pages.
        return _read_kind(str(url)) is not None

    def _read(self, *, target, timeout):
        kind = _read_kind(str(target))
        if kind == "profile":
            return self._profile(target=target, timeout=timeout)
        if kind == "company":
            return self._company(target=target, timeout=timeout)
        if kind == "post":
            return self._post(target=target, timeout=timeout)
        return self._run("job-detail", [job_url(str(target))], timeout)[:1]

    def _post(self, *, target, timeout):
        """One post from its page in the signed-in browser (OpenCLI has no post reader)."""
        url = post_url(target)
        if not opencli_page_api_available():
            raise ReachError(UPSTREAM_BROKEN, "This OpenCLI version cannot read LinkedIn post pages")
        hint = (f"Run `agent-reach login {self.name}` and ask the user to log in to {self.login_hint} "
                "in the Agent Reach browser window it opens. Never log in for them.")
        result = opencli_page_eval(self.site, url, _POST_JS, timeout=timeout, login_hint=hint, mode="load")
        kind = result.get("kind") if isinstance(result, dict) else None
        if kind == "login":
            raise ReachError(NEED_LOGIN, f"Not logged in to {self.login_hint}", hint=hint)
        if kind == "not-found":
            raise ReachError(NOT_FOUND, "LinkedIn says this post was deleted or removed, or it is not visible to you")
        if kind == "rate-limited":
            raise ReachError(RATE_LIMITED, "LinkedIn is limiting page views for this account")
        if kind != "ok":
            raise ReachError(UPSTREAM_BROKEN, f"The LinkedIn post page did not show a post ({kind or 'no answer'})")
        post_id = _post_match(url).group(2)
        text = str(result.get("text") or "")
        title = next((line.strip() for line in text.splitlines() if line.strip()), "")[:120]
        # Counts are only there when the card shows them as text; empty fields are left out.
        raw = {k: result.get(k) for k in ("author", "author_url", "headline", "reshared_text", "reactions",
                                           "comments", "reposts") if result.get(k)}
        raw["id"] = post_id
        return [make_item(title=title or None, url=url, author=result.get("author") or None,
                          published_at=post_time(post_id), text=text or result.get("reshared_text") or None,
                          raw=raw)]

    def _profile(self, *, target, timeout):
        url = profile_url(target)
        # Always name the profile: without --profile-url upstream reads the user's own profile.
        return [_profile_item(item, url) for item in self._run("profile-read", ["--profile-url", url], timeout)[:1]]

    def _posts(self, *, target, limit, timeout):
        rows = self._run("posts", ["--profile-url", profile_url(target), "--limit", str(limit)], timeout)
        return [_post_item(item) for item in rows[:limit]]

    def _company(self, *, target, timeout):
        url = company_url(target)
        return [_company_item(item, url) for item in self._run("company", [url], timeout)[:1]]

    def _people(self, *, query, limit, timeout):
        return [_person_item(item) for item in self._run("people-search", [query, "--limit", str(limit)], timeout)[:limit]]

    def _feed(self, *, limit, timeout):
        return [_post_item(item) for item in self._run("timeline", ["--limit", str(limit)], timeout)[:limit]]

    def validate_params(self, action, params):
        if action == "read":
            kind = _read_kind(str(params["target"]))
            if kind is None:
                raise ReachError(BAD_INPUT, "Expected a LinkedIn job (/jobs/view/<id>), profile (/in/<handle>/), "
                                            "company (/company/<name>/) or post (/posts/..., /feed/update/...) URL; "
                                            "other LinkedIn links: `agent-reach web read <url>`")
            params["target"] = _READ_PAGES[kind](str(params["target"]))
        elif action in ("profile", "posts"):
            params["target"] = profile_url(params["target"])
        elif action == "company":
            params["target"] = company_url(params["target"])
        limits = {"people": PEOPLE_MAX, "posts": POSTS_MAX, "feed": FEED_MAX}
        if action in limits and params.get("limit", 1) > limits[action]:
            raise ReachError(BAD_INPUT, f"limit must be at most {limits[action]} for linkedin {action}")
