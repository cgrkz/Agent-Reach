# -*- coding: utf-8 -*-
"""Web — search (Exa) and read any page (Jina Reader, Exa fallback).

This channel is a fallback: agents that already have working built-in web
search / fetch should use those first.
"""

import http.client
import json
import re
import time
import urllib.request
from urllib.parse import urlsplit

from agent_reach.runtime.result import (
    BAD_INPUT,
    NOT_FOUND,
    RATE_LIMITED,
    UPSTREAM_BROKEN,
    ContentError,
    ReachError,
    make_item,
)
from agent_reach.runtime.run import http_request
from agent_reach.utils.url import normalize_public_http_url

from .base import Action, Channel, Param

_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_ANTIBOT_SCAN_BYTES = 4096
_EXA_MCP = "https://mcp.exa.ai/mcp"
_EXA_HEADER_RE = re.compile(r"^(Title|URL|Published|Author):\s*(.*)$")
_EXA_LIMIT_RE = re.compile(
    r"\b429\b|rate[ _-]?limit|too many requests|\bquota\b|"
    r"(?:usage|request|daily|monthly|free)[ _-]+limit|"
    r"(?:credit|credits|balance).{0,40}(?:exhaust|deplet|insufficient|exceed|reach)|"
    r"(?:out of|insufficient|exhausted).{0,20}credits?",
    re.IGNORECASE,
)


def _exa_error(text: str, rpc_code=None) -> ReachError:
    if rpc_code in (-32602, "-32602"):
        return ReachError(BAD_INPUT, f"Exa rejected the arguments: {text[:300]}")
    if rpc_code in (429, "429") or _EXA_LIMIT_RE.search(text):
        return ReachError(
            RATE_LIMITED, f"Exa: {text[:300]}",
            hint="Exa's hosted search limit was reached. Use the agent's built-in web search or wait before retrying.",
        )
    return ReachError(UPSTREAM_BROKEN, f"Exa: {text[:300]}")


def _is_antibot_page(body: bytes) -> bool:
    """Recognize high-confidence Jina/Cloudflare challenge responses."""
    sample = body[:_ANTIBOT_SCAN_BYTES].decode("utf-8", errors="ignore").casefold()

    jina_captcha_warning = "warning:" in sample and "requiring captcha" in sample
    challenge_structure = any(
        marker in sample
        for marker in (
            "title: just a moment...",
            "## performing security verification",
            "title: attention required! | cloudflare",
        )
    )
    cloudflare_block = "title: attention required! | cloudflare" in sample and (
        "ray id" in sample or "/cdn-cgi/challenge-platform/" in sample
    )
    return (jina_captcha_warning and challenge_structure) or cloudflare_block


# ── error pages returned as if they were content ──
#
# A reader answers HTTP 200 for a site's 404 page, block page or login wall, so
# "the reader returned text" is not proof that the page holds the content. The
# checks below look at what the page says about itself (title, headings,
# reported status, redirect target) and use body phrases only when the page is
# short, so real pages that merely mention "404" or show a "Log in" link pass.

#: Visible text (links, images and URLs reduced) at or below this length is "short".
_SHORT_PAGE_CHARS = 1200
_TITLE_SEP = re.compile(r"\s+[-|·–—/]\s+|\s*\|\s*|:\s+")
_NF_TITLE = re.compile(
    r"(?:(?:page|post|tweet|content|article|file|profile|account|user|video|note|repository|resource)\s+)?"
    r"not\s+found"
    r"|(?:http\s+)?(?:error\s*)?404(?:\s*(?:error|not\s+found|page(?:\s+not\s+found)?|\(not\s+found\)))?"
    r"|(?:this\s+)?page\s+(?:does\s+not|doesn['’]t)\s+exist"
    r"|页面不存在|页面未找到|找不到页面|内容不存在|笔记不存在",
    re.I,
)
_BLOCKED_TITLE = re.compile(
    r"access\s+denied|(?:(?:error\s+)?403\s+)?forbidden|(?:error\s+)?403|attention\s+required!?"
    r"|(?:request\s+)?blocked|you\s+have\s+been\s+blocked|security\s+(?:check|verification)"
    r"|captcha|human\s+verification|are\s+you\s+a\s+(?:human|robot)\??|安全验证|验证码|访问被拒绝",
    re.I,
)
_RATE_TITLE = re.compile(
    r"too\s+many\s+requests|(?:error\s+)?429(?:\s+too\s+many\s+requests)?|rate\s+limit(?:ed|\s+exceeded)?", re.I)
_LOGIN_WORD = (r"(?:log\s*in|sign\s*in|sign\s*up|join\s+now|join\s+linkedin|register|"
               r"create\s+(?:an\s+)?account|登录|登入|注册)")
_LOGIN_TITLE = re.compile(
    rf"{_LOGIN_WORD}(?:\s*(?:or|and|/|&|或)\s*{_LOGIN_WORD})*(?:\s+(?:to|on)\s+[\w.]+)?", re.I)
_NF_BODY = re.compile(
    r"this\s+page\s+(?:does\s+not|doesn['’]t)\s+exist"
    r"|\bpage\s+(?:was\s+)?not\s+found"
    r"|\b(?:post|tweet|content|profile|account|user|video|note)\s+(?:was\s+)?not\s+found"
    r"|\b(?:post|tweet|page|content|video)\s+(?:does\s+not|doesn['’]t|no\s+longer)\s+exists?"
    r"|page\s+you(?:['’]re|\s+are|\s+were)\s+looking\s+for"
    r"|(?:could\s*n['’]?o?t|can\s*['’]?n?o?t|cannot|unable\s+to)(?:\s+seem\s+to)?\s+find\s+(?:the|that|this)\s+page"
    r"|requested\s+url\s+was\s+not\s+found|\b404\s+not\s+found"
    r"|页面不存在|页面未找到|找不到(?:该|此|这个)?页面|内容不存在|笔记不存在",
    re.I,
)
_NF_HEADING = re.compile(
    r"^#{1,6}\s*(?:404\s*[-:]?\s*)?(?:page\s+not\s+found|not\s+found|this\s+page\s+(?:does\s+not|doesn['’]t)\s+exist"
    r"|页面不存在|页面未找到)[\s.!。！]*$",
    re.I | re.M,
)
#: Links an error page tags with its own status, e.g. LinkedIn's `?trk=404_page`.
_FROM_404_LINK = re.compile(r"[?&][\w-]+=404(?:[_-][\w-]+)?(?=[&)\s\"']|$)", re.I)
_BLOCKED_BODY = re.compile(
    r"blocked\s+by\s+network\s+security|you(?:['’]ve|\s+have)\s+been\s+blocked"
    r"|access\s+(?:to\s+this\s+(?:page|resource)\s+)?(?:has\s+been\s+|is\s+)?denied"
    r"|you\s+don['’]t\s+have\s+permission\s+to\s+access|request\s+(?:was\s+|has\s+been\s+)?blocked"
    r"|verify\s+(?:that\s+)?you(?:['’]re|\s+are)\s+(?:a\s+)?human|are\s+you\s+a\s+(?:human|robot)|not\s+a\s+robot"
    r"|(?:complete|solve|enter)\s+(?:the\s+|this\s+)?(?:captcha|security\s+check)|captcha\s+(?:required|challenge|verification)"
    r"|unusual\s+traffic\s+from\s+your\s+(?:computer\s+)?network|checking\s+your\s+browser\s+before\s+accessing"
    r"|enable\s+javascript\s+and\s+cookies\s+to\s+continue|prove\s+your\s+humanity"
    r"|请完成安全验证|安全验证|访问被拒绝|请求被拒绝",
    re.I,
)
_RATE_BODY = re.compile(
    r"too\s+many\s+requests|rate\s+limit\s+exceeded|you(?:['’]ve|\s+have|\s+are)\s+(?:been\s+|being\s+)?rate[\s-]limited"
    r"|请求过于频繁|访问过于频繁",
    re.I,
)
#: Where sites send a logged-out reader instead of the requested page.
_WALL_PATH = re.compile(
    r"/(?:authwall|login|signin|sign_in|signup|uas/login|checkpoint|i/flow/login|accounts/login|account/login"
    r"|users/sign_in)(?:[/?#]|$)", re.I)
_JINA_STATUS = re.compile(r"^Warning:\s*Target URL returned error (\d{3})", re.M)
_JINA_FINAL_URL = re.compile(r"^Final URL:[ \t]*(\S+)", re.M)

_PUBLIC_HINT = ("This is the page the public reader was given; it says nothing about the user's own access. "
                "Try the platform's site tool or the agent's own browser; do not treat this page as the content.")


def _visible_text(text: str) -> str:
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r" \1 ", text)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r" \1 ", t)
    t = re.sub(r"(?:https?|blob):\S+", " ", t)
    t = re.sub(r"[#*_>`|]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _title_has(pattern: "re.Pattern[str]", title: str) -> bool:
    for segment in _TITLE_SEP.split(title):
        segment = re.sub(r"[\s.!?。！？]+$", "", segment.strip())
        if segment and pattern.fullmatch(segment):
            return True
    return False


def page_problem(title, text, *, status=None, final_url=None, url=None):
    """Return a ContentError when a fetched page is an error/block/login page, else None.

    `status` is the HTTP status the reader reported for the target (Jina's
    "Target URL returned error" line); `final_url` is where the target redirected.
    """
    title = str(title or "").strip()
    text = str(text or "")
    visible = _visible_text(text)
    short = len(visible) <= _SHORT_PAGE_CHARS
    error_status = isinstance(status, int) and status >= 400
    said = f" (HTTP {status})" if error_status else ""

    def not_found(reason: str):
        return ContentError(NOT_FOUND, f"The page says this content does not exist{said}: {reason}")

    def unusable(kind: str):
        return ContentError(UPSTREAM_BROKEN, f"The public reader was given {kind}{said} instead of the content",
                            hint=_PUBLIC_HINT)

    # 1. The site reported a not-found status, or the page names itself a 404 page.
    if status in (404, 410) and (short or _NF_BODY.search(visible) or re.search(r"\b404\b", title + text)):
        return not_found("the site answered with a not-found page")
    if _title_has(_NF_TITLE, title) and (short or error_status):
        return not_found(f"page title is {title!r}")
    if _NF_HEADING.search(text) and _FROM_404_LINK.search(text):
        return not_found("the page is the site's not-found page")
    if short and _NF_BODY.search(visible):
        return not_found("the page text says the page does not exist")

    # 2. Login or sign-up walls: the page names itself one, or the reader was redirected to one.
    if _title_has(_LOGIN_TITLE, title):
        return unusable(f"a login/sign-up page (title {title!r})")
    if final_url and final_url != url and _WALL_PATH.search(urlsplit(final_url).path):
        return unusable("a login wall (the link redirected to a sign-in page)")

    # 3. Block, verification and rate-limit pages.
    if status == 429 or (short and (_title_has(_RATE_TITLE, title) or _RATE_BODY.search(visible))):
        return unusable("a rate-limit page")
    if status in (401, 403, 451) and (short or _BLOCKED_BODY.search(visible)):
        return unusable("an access-denied/block page")
    if short and (_title_has(_BLOCKED_TITLE, title) or _BLOCKED_BODY.search(visible)):
        return unusable("a block/verification page")
    if error_status and status >= 500 and short:
        return unusable("a server error page")
    return None


def _public_url(target: str) -> str:
    try:
        return normalize_public_http_url(target)
    except ValueError:
        raise ReachError(BAD_INPUT, "target must be a public http(s) URL") from None


def _exa_call(tool: str, arguments: dict, timeout: float) -> str:
    """Call one tool on Exa's free hosted MCP (no key) and return its text."""
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    ).encode("utf-8")
    started = time.monotonic()
    for attempt in range(2):
        try:
            raw = http_request(
                _EXA_MCP, timeout=max(0.1, timeout - (time.monotonic() - started)), data=body,
                headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            ).decode("utf-8", errors="replace")
            break
        except http.client.IncompleteRead:
            # Read-only provider requests: one retry for a truncated transport,
            # within the original budget. Never retry HTTP 429/403 or tool errors.
            if attempt or time.monotonic() - started >= timeout:
                raise
    payloads = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")] or [raw]
    msg = json.loads(payloads[-1])
    if "error" in msg:
        text = str(msg["error"].get("message", msg["error"]))
        raise _exa_error(text, msg["error"].get("code"))
    result = msg.get("result") or {}
    text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    if result.get("isError"):
        raise _exa_error(text)
    return text


def _parse_exa_text(text: str) -> list:
    """Split Exa's `Title: / URL: / Published: / Author:` blocks into items."""
    items = []
    for block in re.split(r"\n(?=Title: )", "\n" + text.strip()):
        block = block.strip()
        if not block.startswith("Title:"):
            continue
        fields, body = {}, []
        lines = block.splitlines()
        i = 0
        while i < len(lines):
            m = _EXA_HEADER_RE.match(lines[i])
            if not m:
                break
            fields[m.group(1).lower()] = m.group(2).strip()
            i += 1
        for line in lines[i:]:
            if line.strip() in ("Highlights:", "Text:"):
                continue
            body.append(line)
        na = lambda v: None if v in (None, "", "N/A") else v  # noqa: E731
        items.append(
            make_item(
                title=na(fields.get("title")),
                url=na(fields.get("url")),
                author=na(fields.get("author")),
                published_at=na(fields.get("published")),
                text="\n".join(body).strip(),
                raw=fields,
            )
        )
    return items


def _jina_header(body: str) -> str:
    return body.split("Markdown Content:", 1)[0] if "Markdown Content:" in body else body[:_ANTIBOT_SCAN_BYTES]


def _parse_jina(url: str, body: str) -> dict:
    header = _jina_header(body)
    # [ \t]* not \s*: an empty "Title:" must not swallow the next header line.
    title = re.search(r"^Title:[ \t]*(.*)$", header, re.M)
    published = re.search(r"^Published Time:[ \t]*(.*)$", header, re.M)
    content = body.split("Markdown Content:", 1)[1] if "Markdown Content:" in body else body
    return make_item(
        title=title.group(1).strip() if title else None,
        url=url,
        published_at=published.group(1).strip() if published else None,
        text=content.strip(),
    )


def _jina_page_problem(url: str, body: str, item: dict):
    header = _jina_header(body)
    status = _JINA_STATUS.search(header)
    final = _JINA_FINAL_URL.search(header)
    return page_problem(item.get("title"), item.get("text"), url=url,
                        status=int(status.group(1)) if status else None,
                        final_url=final.group(1) if final else None)


class WebChannel(Channel):
    name = "web"
    description = "网页搜索与阅读（Agent 自带工具不可用时的保底）"

    level = "default"
    actions = (
        Action(
            "search",
            "Search the web (Exa semantic search)",
            (
                Param("query", "what to search for"),
                Param("limit", "max results", required=False, type=int, default=5),
            ),
            (("exa", "_exa_search"),),
            live_test={"query": "yt-dlp github repository", "limit": 2},
        ),
        Action(
            "read",
            "Read a web page as clean text",
            (Param("target", "page URL"),),
            (("jina", "_jina_read"), ("exa", "_exa_read")),
            live_test={"target": "https://example.com"},
        ),
    )

    def can_handle(self, url: str) -> bool:
        return True  # Fallback — handles any URL

    def read(self, url: str, timeout: float = 30) -> str:
        """通过 Jina Reader 读取网页，返回 Markdown 全文。"""
        url = normalize_public_http_url(url)
        jina_url = f"https://r.jina.ai/{url}"
        req = urllib.request.Request(
            jina_url,
            headers={"User-Agent": _UA, "Accept": "text/plain"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise ValueError(
                f"Jina Reader response exceeds {_MAX_RESPONSE_BYTES} byte limit"
            )
        if _is_antibot_page(body):
            raise RuntimeError(
                "Jina Reader 返回了反爬验证页，未获取到目标内容；"
                "请改用站点专用工具或浏览器读取"
            )
        return body.decode("utf-8")

    # ── unified entry backends ──

    def _exa_search(self, *, query: str, limit: int, timeout: float) -> list:
        text = _exa_call("web_search_exa", {"query": query, "objective": query, "numResults": limit}, timeout)
        items = _parse_exa_text(text)
        if not items:
            # Do not report an unrecognized response as a successful zero-hit
            # search. The hosted MCP does not give us a verified empty schema.
            raise ReachError(UPSTREAM_BROKEN, "Exa returned no recognizable search results")
        return items[:limit]

    def _exa_read(self, *, target: str, timeout: float) -> list:
        url = _public_url(target)
        try:
            text = _exa_call("web_fetch_exa", {"urls": [url], "maxCharacters": 20000}, timeout)
        except ReachError as exc:
            if exc.code in (UPSTREAM_BROKEN, RATE_LIMITED) and "error fetching url" in exc.message.casefold():
                # Exa could not fetch this one page (e.g. ENTITY_NOT_FOUND): a fact
                # about the page, not an Exa outage or quota, so Exa is not paused.
                raise ContentError(UPSTREAM_BROKEN, exc.message, hint=_PUBLIC_HINT) from None
            raise
        items = _parse_exa_text(text)
        if items:
            items[0]["url"] = items[0]["url"] or url
            item = items[0]
        elif not text.strip():
            raise ReachError(UPSTREAM_BROKEN, "Exa returned no content")
        else:
            item = make_item(url=url, text=text.strip())
        problem = page_problem(item.get("title"), item.get("text"), url=url)
        if problem is not None:
            raise problem
        return [item]

    def _jina_read(self, *, target: str, timeout: float) -> list:
        url = _public_url(target)
        try:
            body = self.read(url, timeout=timeout)
        except RuntimeError as exc:
            raise ReachError(UPSTREAM_BROKEN, str(exc)) from None
        item = _parse_jina(url, body)
        problem = _jina_page_problem(url, body, item)
        if problem is not None:
            raise problem
        return [item]
