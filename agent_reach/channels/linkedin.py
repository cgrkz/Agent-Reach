"""LinkedIn jobs, profiles, companies and posts through upstream OpenCLI in the shared Reach browser.

Read-only by design: only the OpenCLI [read] commands in READ_COMMANDS are ever
run. Connection requests, messaging, inbox, connections, invitations and
analytics commands are not exposed.
"""
import re
from typing import Optional
from urllib.parse import urlsplit

from agent_reach.runtime.result import BAD_INPUT, ReachError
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


#: Pages `read` covers, each with the canonical URL upstream expects.
_READ_PAGES = {"job": job_url, "profile": profile_url, "company": company_url}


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
        Action("read", "Read a LinkedIn link: a job (/jobs/view/), a profile (/in/) or a company page (/company/)",
               (Param("target", "full LinkedIn job, profile or company URL"),),
               (("opencli", "_read"),), timeout=90,
               public_web=("linkedin.com/jobs/view/", "linkedin.com/in/", "linkedin.com/company/")),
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
        return self._run("search", args, timeout)[:limit]

    def health_key(self, action, params):
        # `read` runs a different OpenCLI command per page kind: a broken job
        # reader must not pause profile and company reads.
        if action == "read":
            kind = _read_kind(str(params.get("target", "")))
            if kind:
                return f"read:{kind}"
        return action

    def reads(self, url):
        # `read` covers job, profile and company pages; posts, articles and
        # everything else go to the Web reader, whose content checks reject 404 and sign-up pages.
        return _read_kind(str(url)) is not None

    def _read(self, *, target, timeout):
        kind = _read_kind(str(target))
        if kind == "profile":
            return self._profile(target=target, timeout=timeout)
        if kind == "company":
            return self._company(target=target, timeout=timeout)
        return self._run("job-detail", [job_url(str(target))], timeout)[:1]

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
                raise ReachError(BAD_INPUT, "Expected a LinkedIn job (/jobs/view/<id>), profile (/in/<handle>/) "
                                            "or company (/company/<name>/) URL; other LinkedIn links: `agent-reach "
                                            "web read <url>`")
            params["target"] = _READ_PAGES[kind](str(params["target"]))
        elif action in ("profile", "posts"):
            params["target"] = profile_url(params["target"])
        elif action == "company":
            params["target"] = company_url(params["target"])
        limits = {"people": PEOPLE_MAX, "posts": POSTS_MAX, "feed": FEED_MAX}
        if action in limits and params.get("limit", 1) > limits[action]:
            raise ReachError(BAD_INPUT, f"limit must be at most {limits[action]} for linkedin {action}")
