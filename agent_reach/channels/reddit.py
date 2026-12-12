# -*- coding: utf-8 -*-
"""Reddit browser actions supplement public web search and reading.

Public posts and some comments can be available through an agent's existing
web tools without Reddit login. A blocked anonymous JSON endpoint does not
establish a site-wide login requirement. These actions use managed browser
sessions; request authentication only when the selected path requires it.

Search and read run a small script in a Reddit page of the Agent Reach
browser (OpenCLI's Page API). OpenCLI's own search hydrates every hit through
`/by_id/*.json`, which Reddit's network-security filter blocks on some
networks even for logged-in browsers, while the search page itself loads; so
search reads the results Reddit renders on its search page. Read fetches the
same `/comments/<id>.json` OpenCLI's read uses, keeping the post metadata
(title, score, comment count, date) its adapter drops. When this OpenCLI has
no Page API, both fall back to the OpenCLI adapters.
"""

import datetime as _dt
import json
import re
from urllib.parse import quote, unquote, urlencode, urlsplit

from agent_reach.backends.opencli import (
    opencli_call,
    opencli_items,
    opencli_page_api_available,
    opencli_page_eval,
)
from agent_reach.runtime.result import (
    BAD_INPUT,
    NEED_LOGIN,
    NOT_FOUND,
    PLATFORM_BLOCKED,
    RATE_LIMITED,
    UPSTREAM_BROKEN,
    ReachError,
    make_item,
    unix_to_iso,
)

from .base import Action, Channel, Param

_REDDIT_LOGIN_HINT = (
    "Ask the user to log in to reddit.com in the Agent Reach dedicated browser. Never log in on their behalf."
)
_SECURITY_BLOCK_HINT = (
    "Reddit's network-security filter rejected this request. This is not an expired login; logging in again "
    "will not help. Reddit applies the block per endpoint and network: wait and retry later. The request was not retried."
)

SEARCH_SORTS = ("relevance", "hot", "top", "new", "comments")
SUBREDDIT_SORTS = ("hot", "new", "top", "rising", "controversial")
COMMENT_SORTS = ("best", "top", "new", "controversial", "old", "qa")
TIMES = ("hour", "day", "week", "month", "year", "all")
MAX_COMMENTS = 200
#: "Load more" pages a search may follow after the first; Reddit sends about 7 posts per page,
#: so --limit 100 is about the most one search returns.
_SEARCH_EXTRA_PAGES = 14
_COMMENT_CHARS = 2000
_SELFTEXT_CHARS = 20000
#: Body text kept per post in a subreddit listing; `read` returns the full post.
_LISTING_TEXT_CHARS = 2000
#: Communities one search may return; Reddit sends 10 per page.
COMMUNITY_LIMIT = 50
_COMMUNITY_EXTRA_PAGES = 5
_COMMUNITY_TEXT_CHARS = 1000
#: About requests (member counts, creation dates) a community search runs at once.
_ABOUT_CONCURRENCY = 5


def _reddit(args, timeout: float) -> list:
    items = opencli_items(opencli_call("reddit", list(args), timeout=timeout, login_hint=_REDDIT_LOGIN_HINT))
    if not items:
        raise ReachError(UPSTREAM_BROKEN, "OpenCLI finished but returned no items")
    return items


# ── page scripts (run inside a www.reddit.com page; must stay self-contained) ──

# Reads the result cards Reddit server-renders on /search/ and follows the
# page's own "load more" partials. No JSON API is called.
_SEARCH_JS = r"""
(async () => {
  const LIMIT = __LIMIT__, QUERY = __QUERY__, EXTRA_PAGES = __PAGES__, PAGE = __PAGE__;
  // Plain cards and cards with a matching-text preview carry the same fields.
  const CARDS = '[data-testid="search-post-unit"], [data-testid="search-post-with-content-preview"]';
  const origin = location.origin;
  const rows = [], seen = new Set(), followed = new Set();
  const num = (el) => { const v = Number(el && el.getAttribute('number')); return Number.isFinite(v) ? v : null; };
  function collect(root) {
    let units = 0;
    for (const unit of root.querySelectorAll(CARDS)) {
      units++;
      if (rows.length >= LIMIT) break;
      let ctx = {};
      for (const el of unit.querySelectorAll('[data-faceplate-tracking-context]')) {
        try {
          const c = JSON.parse(el.getAttribute('data-faceplate-tracking-context'));
          if (c && c.post && c.post.id) { ctx = c; break; }
        } catch (e) { /* not post telemetry */ }
      }
      const link = unit.querySelector('a[data-testid="post-title-text"]') || unit.querySelector('a[data-testid="post-title"]')
        || unit.querySelector('a[href*="/comments/"]');
      const href = (link && link.getAttribute('href')) || '';
      const m = href.match(/\/comments\/([a-z0-9]+)/i);
      const id = String((ctx.post && ctx.post.id) || '').replace(/^t3_/, '') || (m ? m[1] : '');
      if (!id || seen.has(id)) continue;
      seen.add(id);
      let score = null, comments = null;
      for (const span of unit.querySelectorAll('[data-testid="search-counter-row"] > span')) {
        const n = span.querySelector('faceplate-number');
        if (!n) continue;
        if (/comment/i.test(span.textContent)) comments = num(n);
        else if (/vote|point/i.test(span.textContent)) score = num(n);
      }
      const time = unit.querySelector('time[datetime]');
      const ago = unit.querySelector('faceplate-timeago[ts]');
      rows.push({
        id,
        title: (ctx.post && ctx.post.title) || (link && link.textContent.trim()) || '',
        subreddit: (ctx.subreddit && ctx.subreddit.name) || '',
        author: (ctx.profile && ctx.profile.name) || '',
        url: href ? new URL(href, origin).href : '',
        created: (time && time.getAttribute('datetime')) || (ago && ago.getAttribute('ts')) || '',
        score,
        comments,
        snippet: (ctx.search && typeof ctx.search.snippet === 'string') ? ctx.search.snippet : '',
        snippet_id: (ctx.search && typeof ctx.search.snippet_id === 'string') ? ctx.search.snippet_id : '',
        nsfw: Boolean(ctx.post && ctx.post.nsfw),
        spoiler: Boolean(ctx.post && ctx.post.spoiler),
      });
    }
    return units;
  }
  function nextPage(root) {
    for (const partial of root.querySelectorAll('faceplate-partial[src]')) {
      let url;
      try { url = new URL(partial.getAttribute('src'), origin); } catch (e) { continue; }
      // Site-wide (/svc/shreddit/search/) or subreddit-scoped (/svc/shreddit/r/<sub>/search/) pages.
      if (url.origin !== origin || !/^\/svc\/shreddit\/(?:r\/[A-Za-z0-9_]+\/)?search(?:\/|$)/.test(url.pathname)) continue;
      if (!url.searchParams.get('cursor')) continue;
      if (url.searchParams.has('q') && url.searchParams.get('q') !== QUERY) continue;
      const next = url.pathname + url.search;
      if (!followed.has(next)) return next;
    }
    return '';
  }
  // A warm tab already on Reddit fetches the search page instead of loading it.
  let root = document, path = location.pathname;
  if (!__NAVIGATED__) {
    let response, html;
    try {
      response = await fetch(PAGE, { credentials: 'include' });
      html = await response.text();
    } catch (e) { return { kind: 'need-page', detail: 'network error' }; }
    if (response.status === 429) return { kind: 'rate-limited' };
    if (!response.ok || /blocked by network security/i.test(html)) return { kind: 'need-page', detail: 'HTTP ' + response.status };
    root = new DOMParser().parseFromString(html, 'text/html');
    path = new URL(response.url, origin).pathname;
  }
  const units = collect(root);
  if (!units) {
    const text = (root.body && (root.body.innerText || root.body.textContent)) || '';
    if (/blocked by network security/i.test(text)) return { kind: 'blocked' };
    if (/too many requests|whoa there, pardner/i.test(text)) return { kind: 'rate-limited' };
    if (/\/login\/?$|\/account\/login/.test(path)) return { kind: 'login' };
    // Normal Reddit pages embed a reCAPTCHA frame for the login dialog, so only a
    // challenge form or a challenge page title counts as a verification wall.
    if (root.querySelector('#challenge-form')
        || /just a moment|security verification|prove your humanity/i.test(root.title)) return { kind: 'challenge' };
    if (/no (?:results|posts) found|couldn.t find any results/i.test(text)) return { kind: 'ok', rows: [], empty: true };
    return { kind: 'malformed', detail: 'the search page showed no result cards', title: root.title };
  }
  let partial = '';
  for (let page = 0; rows.length < LIMIT && page < EXTRA_PAGES; page++) {
    const next = nextPage(root);
    if (!next) break;
    followed.add(next);
    let response, text;
    try {
      response = await fetch(next, { credentials: 'include' });
      text = await response.text();
    } catch (e) { partial = 'network error'; break; }
    if (response.status === 429) { partial = 'rate-limited'; break; }
    if (!response.ok || /blocked by network security/i.test(text)) { partial = 'HTTP ' + response.status; break; }
    root = new DOMParser().parseFromString(text, 'text/html');
    if (!collect(root)) break;
  }
  return { kind: 'ok', rows, partial };
})()
"""

# Same request as OpenCLI's `reddit read`, returning the fields its rows drop.
_READ_JS = r"""
(async () => {
  const SORT = __SORT__, LIMIT = __LIMIT__, DEPTH = __DEPTH__;
  const COMMENT_CHARS = __COMMENT_CHARS__, SELFTEXT_CHARS = __SELFTEXT_CHARS__;
  let POST_ID = __POST_ID__;
  if (!POST_ID) {
    // Links without an id (e.g. /r/<sub>/s/<code> share links) redirect to the post page.
    const m = location.pathname.match(/\/comments\/([a-z0-9]+)/i);
    if (!m) return { kind: 'not-post', path: location.pathname };
    POST_ID = m[1].toLowerCase();
  }
  const path = '/comments/' + POST_ID + '.json?sort=' + encodeURIComponent(SORT) + '&limit=' + LIMIT
    + '&depth=' + DEPTH + '&raw_json=1';
  let response, text;
  try {
    response = await fetch(path, { credentials: 'include' });
    text = await response.text();
  } catch (e) { return { kind: 'error', detail: String((e && e.message) || e) }; }
  const status = response.status;
  const html = /text\/html/i.test(response.headers.get('content-type') || '') || /^\s*</.test(text);
  if (html && /blocked by network security/i.test(text)) return { kind: 'blocked', status };
  if (status === 429) return { kind: 'rate-limited', status };
  if (html) return { kind: 'html', status, preview: text.replace(/\s+/g, ' ').slice(0, 160) };
  let data;
  try { data = JSON.parse(text); } catch (e) { return { kind: 'malformed', status, detail: 'invalid JSON' }; }
  if (!response.ok) return { kind: 'http', status, reason: (data && typeof data.reason === 'string') ? data.reason : '' };
  const post = data && data[0] && data[0].data && data[0].data.children && data[0].data.children[0]
    && data[0].data.children[0].data;
  const listing = data && data[1] && data[1].data && data[1].data.children;
  if (!post || !Array.isArray(listing)) return { kind: 'malformed', status, detail: 'unexpected listing shape' };
  const clip = (s, n) => { s = typeof s === 'string' ? s : ''; return s.length > n ? s.slice(0, n) + ' [...]' : s; };
  const comments = [];
  let hidden = 0;
  (function walk(children, depth) {
    for (const node of children || []) {
      if (!node || !node.data) continue;
      if (node.kind === 'more') { hidden += Number(node.data.count) || 0; continue; }
      if (node.kind !== 't1') continue;
      const d = node.data;
      comments.push({
        id: d.id || '', parent_id: d.parent_id || '', depth,
        author: d.author || '[deleted]',
        score: d.score_hidden ? null : (typeof d.score === 'number' ? d.score : null),
        created_utc: d.created_utc || 0,
        body: clip(d.body, COMMENT_CHARS),
        permalink: d.permalink || '',
        stickied: Boolean(d.stickied),
        distinguished: d.distinguished || '',
      });
      const replies = d.replies && d.replies.data && d.replies.data.children;
      if (Array.isArray(replies)) walk(replies, depth + 1);
    }
  })(listing, 0);
  return {
    kind: 'ok',
    post: {
      id: post.id || POST_ID,
      title: post.title || '',
      author: post.author || '[deleted]',
      subreddit: post.subreddit_name_prefixed || (post.subreddit ? 'r/' + post.subreddit : ''),
      score: typeof post.score === 'number' ? post.score : null,
      upvote_ratio: typeof post.upvote_ratio === 'number' ? post.upvote_ratio : null,
      num_comments: typeof post.num_comments === 'number' ? post.num_comments : null,
      created_utc: post.created_utc || 0,
      permalink: post.permalink || '',
      selftext: clip(post.selftext, SELFTEXT_CHARS),
      link_url: post.is_self ? '' : (post.url_overridden_by_dest || post.url || ''),
      post_hint: post.post_hint || '',
      flair: post.link_flair_text || '',
      nsfw: Boolean(post.over_18),
      spoiler: Boolean(post.spoiler),
      locked: Boolean(post.locked),
      removed: post.removed_by_category || '',
    },
    comments,
    hidden,
  };
})()
"""

# Runs on the subreddit's own listing page (/r/<name>/[<sort>/]). Reddit blocks
# its /hot.json, /new.json and /rising.json listings on some networks even for a
# logged-in browser, while /r/<name>.json (hot) and /top.json still answer from
# the page. So: the listing JSON where it answers, else the posts the page
# itself rendered. No request is made that the page would not make anyway.
_SUBREDDIT_JS = r"""
(async () => {
  const LIMIT = __LIMIT__, NAME = __NAME__, SORT = __SORT__, TIME = __TIME__, CHARS = __CHARS__;
  const origin = location.origin;
  const rows = [], seen = new Set();
  const int = (v) => { const n = Number(v); return v !== null && v !== '' && Number.isFinite(n) ? Math.trunc(n) : null; };
  const clip = (s) => String(s || '').trim().slice(0, CHARS);
  async function fromListing() {
    const path = SORT === 'hot' ? `/r/${NAME}.json` : (SORT === 'top' ? `/r/${NAME}/top.json` : '');
    if (!path) return;
    const q = new URLSearchParams({ limit: String(Math.min(100, LIMIT)), raw_json: '1' });
    if (SORT === 'top') q.set('t', TIME);
    let data;
    try {
      const r = await fetch(`${path}?${q}`, { credentials: 'include', headers: { accept: 'application/json' } });
      if (!r.ok) return;
      data = await r.json();
    } catch (e) { return; }
    for (const child of (data && data.data && data.data.children) || []) {
      const p = child && child.data;
      if (!p || !p.id || seen.has(p.id) || rows.length >= LIMIT) continue;
      seen.add(p.id);
      rows.push({
        id: p.id, title: p.title || '', subreddit: p.subreddit || NAME, author: p.author || '',
        url: p.permalink ? origin + p.permalink : '', created_utc: p.created_utc || 0,
        score: int(p.score), num_comments: int(p.num_comments), selftext: clip(p.selftext),
        link_url: p.is_self ? '' : (p.url_overridden_by_dest || ''), flair: p.link_flair_text || '',
        stickied: Boolean(p.stickied), nsfw: Boolean(p.over_18),
      });
    }
  }
  function fromPage() {
    for (const card of document.querySelectorAll('shreddit-post')) {
      if (rows.length >= LIMIT) break;
      const permalink = card.getAttribute('permalink') || '';
      const m = permalink.match(/\/comments\/([a-z0-9]+)/i);
      const id = String(card.getAttribute('id') || '').replace(/^t3_/, '') || (m ? m[1] : '');
      if (!id || seen.has(id)) continue;
      seen.add(id);
      const url = permalink ? new URL(permalink, origin).href : '';
      const href = card.getAttribute('content-href') || '';
      const body = card.querySelector('[slot="text-body"]');
      rows.push({
        id, title: card.getAttribute('post-title') || '', subreddit: card.getAttribute('subreddit-name') || NAME,
        author: card.getAttribute('author') || '', url, created: card.getAttribute('created-timestamp') || '',
        score: int(card.getAttribute('score')), num_comments: int(card.getAttribute('comment-count')),
        selftext: body ? clip(body.innerText || body.textContent) : '',
        link_url: href && !/\/comments\//.test(href) ? href : '',
        stickied: card.hasAttribute('stickied'), nsfw: card.hasAttribute('nsfw'),
      });
    }
  }
  await fromListing();
  if (rows.length < LIMIT && __NAVIGATED__) {
    fromPage();
    // Reddit renders a few posts first and loads the rest on scroll. Scroll (read-only)
    // until enough posts are there or two rounds bring nothing new.
    for (let round = 0, idle = 0; rows.length < LIMIT && round < 8 && idle < 2; round++) {
      const before = rows.length;
      window.scrollTo(0, document.documentElement.scrollHeight);
      await new Promise((resolve) => setTimeout(resolve, 700));
      fromPage();
      idle = rows.length > before ? 0 : idle + 1;
    }
  }
  if (rows.length) return { kind: 'ok', rows };
  // A warm tab skipped the page load; without listing data, the page itself is needed.
  if (!__NAVIGATED__) return { kind: 'need-page' };
  const text = (document.body && (document.body.innerText || document.body.textContent)) || '';
  if (/blocked by network security/i.test(text)) return { kind: 'blocked' };
  if (/too many requests|whoa there, pardner/i.test(text)) return { kind: 'rate-limited' };
  if (/\/login\/?$|\/account\/login/.test(location.pathname)) return { kind: 'login' };
  // A missing, private or banned community renders Reddit's generic shell: no
  // community header and the site-wide title instead of the community name.
  if (!document.querySelector('shreddit-subreddit-header, shreddit-subreddit-title')
      && /^reddit\b.*heart of the internet/i.test(document.title)) return { kind: 'no-subreddit' };
  // Normal Reddit pages embed a reCAPTCHA frame for the login dialog, so only a
  // challenge form or a challenge page title counts as a verification wall.
  if (document.querySelector('#challenge-form')
      || /just a moment|security verification|prove your humanity/i.test(document.title)) return { kind: 'challenge' };
  return { kind: 'ok', rows: [], empty: true };
})()
"""


# Reads the community cards Reddit server-renders on /search/?type=communities (the
# Communities tab) and follows its "load more" partials, like _SEARCH_JS. Reddit's
# /subreddits/search.json is refused on some networks, while each community's
# /r/<name>/about.json answers from the page; ABOUT of those run at a time to add
# member counts and creation dates. A failed about request leaves those fields empty.
_COMMUNITIES_JS = r"""
(async () => {
  const LIMIT = __LIMIT__, QUERY = __QUERY__, EXTRA_PAGES = __PAGES__, PAGE = __PAGE__;
  const ABOUT = __ABOUT__, CHARS = __CHARS__;
  const origin = location.origin;
  const rows = [], seen = new Set(), followed = new Set();
  const int = (v) => { const n = Number(v); return v !== null && v !== '' && Number.isFinite(n) ? Math.trunc(n) : null; };
  function collect(root) {
    let cards = 0;
    for (const card of root.querySelectorAll('[data-testid="search-community"]')) {
      cards++;
      if (rows.length >= LIMIT) break;
      let sub = {};
      for (const el of card.querySelectorAll('[data-faceplate-tracking-context]')) {
        try {
          const c = JSON.parse(el.getAttribute('data-faceplate-tracking-context'));
          if (c && c.subreddit && c.subreddit.name) { sub = c.subreddit; break; }
        } catch (e) { /* not community telemetry */ }
      }
      const link = card.querySelector('a[href^="/r/"]');
      const m = ((link && link.getAttribute('href')) || '').match(/^\/r\/([A-Za-z0-9_]+)/);
      const name = String(sub.name || (m ? m[1] : ''));
      if (!name || seen.has(name.toLowerCase())) continue;
      seen.add(name.toLowerCase());
      let visitors = null, contributions = null;
      for (const n of card.querySelectorAll('faceplate-number[number]')) {
        const label = (n.parentElement && n.parentElement.textContent) || '';
        if (/visitor/i.test(label)) visitors = int(n.getAttribute('number'));
        else if (/contribution/i.test(label)) contributions = int(n.getAttribute('number'));
      }
      const desc = card.querySelector('[data-testid="search-subreddit-desc-text"]');
      rows.push({
        name, id: String(sub.id || ''), description: desc ? desc.textContent.trim().slice(0, CHARS) : '',
        weekly_visitors: visitors, weekly_contributions: contributions,
        nsfw: Boolean(sub.nsfw), quarantined: Boolean(sub.quarantined),
      });
    }
    return cards;
  }
  function nextPage(root) {
    for (const partial of root.querySelectorAll('faceplate-partial[src]')) {
      let url;
      try { url = new URL(partial.getAttribute('src'), origin); } catch (e) { continue; }
      if (url.origin !== origin || !/^\/svc\/shreddit\/search(?:\/|$)/.test(url.pathname)) continue;
      if (!url.searchParams.get('cursor') || url.searchParams.get('type') !== 'communities') continue;
      if (url.searchParams.has('q') && url.searchParams.get('q') !== QUERY) continue;
      const next = url.pathname + url.search;
      if (!followed.has(next)) return next;
    }
    return '';
  }
  // A warm tab already on Reddit fetches the search page instead of loading it.
  let root = document, path = location.pathname;
  if (!__NAVIGATED__) {
    let response, html;
    try {
      response = await fetch(PAGE, { credentials: 'include' });
      html = await response.text();
    } catch (e) { return { kind: 'need-page', detail: 'network error' }; }
    if (response.status === 429) return { kind: 'rate-limited' };
    if (!response.ok || /blocked by network security/i.test(html)) return { kind: 'need-page', detail: 'HTTP ' + response.status };
    root = new DOMParser().parseFromString(html, 'text/html');
    path = new URL(response.url, origin).pathname;
  }
  const cards = collect(root);
  if (!cards) {
    const text = (root.body && (root.body.innerText || root.body.textContent)) || '';
    if (/blocked by network security/i.test(text)) return { kind: 'blocked' };
    if (/too many requests|whoa there, pardner/i.test(text)) return { kind: 'rate-limited' };
    if (/\/login\/?$|\/account\/login/.test(path)) return { kind: 'login' };
    if (root.querySelector('#challenge-form')
        || /just a moment|security verification|prove your humanity/i.test(root.title)) return { kind: 'challenge' };
    if (/no (?:results|communities) found|couldn.t find any results/i.test(text)) return { kind: 'ok', rows: [], empty: true };
    return { kind: 'malformed', detail: 'the search page showed no community cards', title: root.title };
  }
  let partial = '';
  for (let page = 0; rows.length < LIMIT && page < EXTRA_PAGES; page++) {
    const next = nextPage(root);
    if (!next) break;
    followed.add(next);
    let response, text;
    try {
      response = await fetch(next, { credentials: 'include' });
      text = await response.text();
    } catch (e) { partial = 'network error'; break; }
    if (response.status === 429) { partial = 'rate-limited'; break; }
    if (!response.ok || /blocked by network security/i.test(text)) { partial = 'HTTP ' + response.status; break; }
    root = new DOMParser().parseFromString(text, 'text/html');
    if (!collect(root)) break;
  }
  // Member counts and creation dates: one small request per community, ABOUT at a time.
  let about = 'ok', cursor = 0;
  async function worker() {
    while (cursor < rows.length && about === 'ok') {
      const row = rows[cursor++];
      let response;
      try {
        response = await fetch('/r/' + encodeURIComponent(row.name) + '/about.json?raw_json=1',
          { credentials: 'include', headers: { accept: 'application/json' } });
      } catch (e) { continue; }
      if (response.status === 429) { about = 'rate-limited'; return; }
      if (!response.ok) continue;  // private or banned communities answer 403/404
      let data;
      try { data = (await response.json()).data || {}; } catch (e) { continue; }
      row.members = int(data.subscribers);
      row.title = String(data.title || '');
      row.created_utc = Number(data.created_utc) || 0;
      row.type = String(data.subreddit_type || '');
      if (!row.description) row.description = String(data.public_description || '').trim().slice(0, CHARS);
    }
  }
  await Promise.all(Array.from({ length: Math.min(ABOUT, rows.length) }, worker));
  return { kind: 'ok', rows, partial, about };
})()
"""


def _fill(template: str, **values) -> str:
    for key, value in values.items():
        template = template.replace(f"__{key.upper()}__", json.dumps(value))
    return template


# ── shaping ──


def _iso(value) -> str | None:
    """Reddit page timestamps ("2026-12-12T07:43:15.771000+0000", "...Z") or unix seconds to UTC ISO."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return unix_to_iso(value)
    text = str(value or "").strip()
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?", text)
    if not m:
        return None
    zone = (m.group(2) or "Z").replace("Z", "+00:00")
    if re.fullmatch(r"[+-]\d{4}", zone):
        zone = zone[:3] + ":" + zone[3:]
    try:
        moment = _dt.datetime.fromisoformat(m.group(1) + zone)
    except ValueError:
        return None
    return moment.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _meta_line(subreddit: str, author: str, score, comments) -> str:
    sub = str(subreddit or "")
    parts = [sub if sub.startswith("r/") or not sub else "r/" + sub]
    if author:
        parts.append("u/" + author)
    if _count(score) is not None:
        parts.append(f"{score} points")
    if _count(comments) is not None:
        parts.append(f"{comments} comments")
    return " · ".join(p for p in parts if p)


def _post_item(row: dict) -> dict:
    """One post from a search card, an OpenCLI search/subreddit row, or a read result."""
    score = _count(row.get("score", row.get("upvotes")))
    comments = _count(row.get("num_comments", row.get("comments")))
    body = str(row.get("selftext") or "").strip()
    snippet = str(row.get("snippet") or "").strip()
    if not body and snippet:
        # Search cards quote the matching text: the post's own, or a comment's.
        body = ("Matching comment: " if str(row.get("snippet_id") or "").startswith("t1_") else "") + snippet
    link = str(row.get("url_overridden_by_dest") or row.get("link_url") or "").strip()
    meta = _meta_line(row.get("subreddit", ""), str(row.get("author") or ""), score, comments)
    created = row.get("created_utc") or row.get("created")
    raw = {**row, "score": score, "num_comments": comments}
    return make_item(
        title=row.get("title") or None,
        url=row.get("url") or None,
        author=row.get("author") or None,
        published_at=_iso(created),
        text="\n\n".join(p for p in (meta, body, link if link not in body else "") if p) or None,
        raw=raw,
    )


def pick_comments(comments: list, limit: int) -> list:
    """Up to `limit` comments in thread order, mixing breadth and depth.

    Each comment ranks by its depth plus its place among its siblings (Reddit
    sends them best first), and always after its parent. So the best top-level
    comments come with their best replies, a big thread does not fill the budget
    with top-level comments alone, and every kept reply's parent is kept too.
    `comments` is in thread order (each reply after its parent), as the page script walks it.
    """
    rank, depths = [], []
    open_at = []  # open_at[d] = [index of the latest comment at depth d, replies seen under it]
    roots = 0
    for i, c in enumerate(comments):
        # A reply whose parent is missing hangs on the deepest comment still open.
        depth = min(max(0, int(c.get("depth") or 0)), len(open_at))
        del open_at[depth:]
        if depth == 0:
            place, above = roots, -1
            roots += 1
        else:
            parent = open_at[depth - 1]
            place, above = parent[1], rank[parent[0]]
            parent[1] += 1
        rank.append(max(depth + place, above + 1))
        depths.append(depth)
        open_at.append([i, 0])
    order = sorted(range(len(comments)), key=lambda i: (rank[i], depths[i], i))
    chosen = set(order[:max(0, limit)])
    return [c for i, c in enumerate(comments) if i in chosen]


def _comment_text(c: dict) -> str:
    pad = "  " * int(c.get("depth") or 0)
    score = f" ({c['score']} points)" if _count(c.get("score")) is not None else ""
    lines = (str(c.get("body") or "").strip() or "[no text]").splitlines()
    out = [f"{pad}@{c.get('author') or '[deleted]'}{score}: {lines[0]}"]
    out += [f"{pad}  {line}" if line.strip() else "" for line in lines[1:]]
    return "\n".join(out)


def read_item(result: dict, *, comments: int, sort: str) -> dict:
    """The unified read item: post fields plus up to `comments` comments rendered into `text`."""
    post = dict(result.get("post") or {})
    if not post.get("removed"):
        # A removed or deleted post keeps its title; Reddit says so only in the body.
        body = str(post.get("selftext") or "").strip()
        post["removed"] = {"[removed]": "removed", "[deleted]": "deleted"}.get(body, "")
    every = [c for c in result.get("comments") or [] if isinstance(c, dict)]
    shown = pick_comments(every, comments)
    permalink = str(post.get("permalink") or "")
    post["url"] = "https://www.reddit.com" + permalink if permalink.startswith("/") else None
    item = _post_item(post)
    total = _count(post.get("num_comments"))
    parts = [str(post.get("title") or "")]
    if item["text"]:
        parts.append(item["text"])
    if shown:
        of = f" of {total}" if total is not None else ""
        parts.append(f"--- {len(shown)}{of} comments, sorted by {sort} ---")
        parts.extend(_comment_text(c) for c in shown)
    missing = []
    if len(every) > len(shown):
        missing.append(f"{len(every) - len(shown)} cut by --comments {comments} (max {MAX_COMMENTS})")
    if total is not None and total > len(every):
        missing.append(f"{total - len(every)} not returned by Reddit (deleted, removed or nested deeper)")
    if missing:
        parts.append(f"[comments not shown: {'; '.join(missing)}]")
    item["text"] = "\n\n".join(p for p in parts if p).strip() or None
    item["raw"] = {**item["raw"], "comment_sort": sort, "comments_shown": len(shown),
                   "comments_loaded": len(every), "comments_hidden": result.get("hidden", 0), "comments": shown}
    return item


def read_target(target: str) -> tuple:
    """(post id or None, www.reddit.com page to open) for a post link, redd.it link, t3_ fullname or bare id.

    Share links (/r/<sub>/s/<code>) carry no post id and give None: the
    browser follows them and the page script reads the id from where it
    lands. Only www.reddit.com pages are ever opened.
    """
    t = str(target).strip()
    m = re.fullmatch(r"(?:t3_)?([a-z0-9]{2,12})", t, re.I)
    if m:
        pid = m.group(1).lower()
        return pid, f"https://www.reddit.com/comments/{pid}/"
    try:
        parts = urlsplit(t if "://" in t else "https://" + t)
        host = (parts.hostname or "").lower()
    except ValueError:
        parts, host = None, ""
    path = [p for p in (parts.path if parts else "").split("/") if p]
    pid = None
    if host == "redd.it" and len(path) == 1:
        pid = path[0]
    elif (host == "reddit.com" or host.endswith(".reddit.com")) and "comments" in path:
        i = path.index("comments")
        pid = path[i + 1] if i + 1 < len(path) else ""
    elif host == "reddit.com" or host.endswith(".reddit.com"):
        if len(path) == 4 and path[0] in ("r", "u", "user") and path[2] == "s":
            return None, "https://www.reddit.com/" + "/".join(quote(unquote(p), safe="") for p in path) + "/"
        raise ReachError(BAD_INPUT, "not a Reddit post link; for a subreddit's posts use "
                         "`agent-reach reddit subreddit NAME`")
    if pid and re.fullmatch(r"[a-z0-9]{2,12}", pid, re.I):
        return pid.lower(), f"https://www.reddit.com/comments/{pid.lower()}/"
    raise ReachError(BAD_INPUT, "target must be a reddit.com post link, a redd.it link or a post id")


def _community_item(row: dict) -> dict:
    """One community card from the Communities search tab, plus its about data when it answered."""
    name = str(row.get("name") or "").strip()
    members = _count(row.get("members"))
    visitors = _count(row.get("weekly_visitors"))
    contributions = _count(row.get("weekly_contributions"))
    created = _iso(row.get("created_utc")) if row.get("created_utc") else None
    kind = str(row.get("type") or "").strip()
    facts = [f"r/{name}"]
    facts += [f"{n:,} {label}" for n, label in ((members, "members"), (visitors, "weekly visitors"),
                                                 (contributions, "weekly contributions")) if n is not None]
    if created:
        facts.append(f"since {created[:10]}")
    facts += [flag for flag, on in (("NSFW", row.get("nsfw")), ("quarantined", row.get("quarantined")),
                                    (kind, kind and kind != "public")) if on]
    title = str(row.get("title") or "").strip()
    description = str(row.get("description") or "").strip()
    raw = {"name": name, "id": row.get("id") or None, "title": title or None, "description": description or None,
           "members": members, "weekly_visitors": visitors, "weekly_contributions": contributions,
           "created_at": created, "type": kind or None, "nsfw": bool(row.get("nsfw")),
           "quarantined": bool(row.get("quarantined"))}
    return make_item(
        title=f"r/{name}" + (f": {title}" if title and title.lower() != name.lower() else ""),
        url=f"https://www.reddit.com/r/{name}/",
        text="\n\n".join(p for p in (" · ".join(facts), description) if p),
        raw=raw,
    )


def _page_error(result, what: str) -> ReachError:
    kind = result.get("kind") if isinstance(result, dict) else None
    if kind == "blocked":
        return ReachError(UPSTREAM_BROKEN, f"Reddit blocked the {what} with its \"blocked by network security\" page",
                          hint=_SECURITY_BLOCK_HINT)
    if kind == "rate-limited":
        return ReachError(RATE_LIMITED, f"Reddit rate limited the {what} (HTTP 429)")
    if kind == "login":
        return ReachError(NEED_LOGIN, f"Reddit sent the {what} to its login page", hint=_REDDIT_LOGIN_HINT)
    if kind == "challenge":
        return ReachError(PLATFORM_BLOCKED, f"Reddit showed a verification challenge instead of the {what}")
    if kind == "html":
        status = result.get("status")
        if re.search(r"log\s*in|sign\s*in", str(result.get("preview", "")), re.I):
            return ReachError(NEED_LOGIN, f"Reddit answered the {what} with a login page (HTTP {status})",
                              hint=_REDDIT_LOGIN_HINT)
        return ReachError(UPSTREAM_BROKEN, f"Reddit answered the {what} with an HTML page instead of data (HTTP {status})")
    if kind == "not-post":
        return ReachError(UPSTREAM_BROKEN, "This Reddit link did not open a post page")
    if kind == "http":
        status, reason = result.get("status"), result.get("reason") or ""
        detail = f"HTTP {status}" + (f": {reason}" if reason else "")
        if status in (403, 404):
            return ReachError(NOT_FOUND, f"Reddit post is not accessible ({detail})")
        return ReachError(UPSTREAM_BROKEN, f"Reddit {what} failed ({detail})")
    detail = result.get("detail") if isinstance(result, dict) else None
    return ReachError(UPSTREAM_BROKEN, f"Reddit {what} returned an unexpected page" + (f": {detail}" if detail else ""))


#: Results of a warm-tab attempt that a real page load may fix.
_LOAD_RETRY_KINDS = frozenset({"need-page", "blocked", "html"})


def _page_eval(url: str, script: str, *, timeout: float, mode: str):
    """Run a page script on a warm Reddit tab; reload the page once if the shortcut did not work."""
    result = opencli_page_eval("reddit", url, script, timeout=timeout, login_hint=_REDDIT_LOGIN_HINT, mode=mode)
    if mode == "reuse" and isinstance(result, dict) and result.get("kind") in _LOAD_RETRY_KINDS:
        result = opencli_page_eval("reddit", url, script, timeout=timeout, login_hint=_REDDIT_LOGIN_HINT, mode="load")
    return result


def _search_url(query: str, sort: str, time: str, subreddit: str) -> str:
    params = {"q": query, "type": "posts", "sort": sort, "t": time}
    base = "https://www.reddit.com"
    if subreddit:
        base += "/r/" + quote(subreddit, safe="")
        params["restrict_sr"] = "1"
    return f"{base}/search/?{urlencode(params)}"


def _communities_url(query: str) -> str:
    return "https://www.reddit.com/search/?" + urlencode({"q": query, "type": "communities"})


def _subreddit_url(name: str, sort: str, time: str) -> str:
    url = f"https://www.reddit.com/r/{quote(name, safe='')}/" + ("" if sort == "hot" else f"{sort}/")
    return url + (f"?{urlencode({'t': time})}" if sort in ("top", "controversial") else "")


def _subreddit_name(value: str) -> str:
    name = str(value or "").strip().removeprefix("/").removeprefix("r/")
    if name and not re.fullmatch(r"[A-Za-z0-9_]{2,21}", name):
        raise ReachError(BAD_INPUT, "subreddit must be a subreddit name like python (without r/)")
    return name


def _choice(params: dict, key: str, allowed: tuple) -> None:
    value = str(params.get(key) or "").strip().lower()
    if value not in allowed:
        raise ReachError(BAD_INPUT, f"{key} must be one of: {', '.join(allowed)}")
    params[key] = value


class RedditChannel(Channel):
    name = "reddit"
    description = "Reddit 帖子和评论"

    level = "optional"
    login_url = "https://www.reddit.com/login/"
    tools = ("opencli",)
    prereqs = ("node", "chrome")

    def setup_problems(self):
        from agent_reach.runtime.browser_binding import setup_problems

        return setup_problems(self.name)

    actions = (
        Action(
            "search",
            "Search posts with Reddit's own search in the Agent Reach browser; public web search only before "
            "Reddit is added or when site search fails",
            (
                Param("query", "what to search for"),
                Param("limit", "max results", required=False, type=int, default=5),
                Param("sort", "relevance, hot, top, new or comments", required=False, default="relevance"),
                Param("time", "hour, day, week, month, year or all", required=False, default="all"),
                Param("subreddit", "only search this subreddit (name without r/)", required=False, default=""),
            ),
            (("opencli", "_opencli_search"),),
            live_test={"query": "python", "limit": 2},
            public_web=("reddit.com/r/",),
        ),
        Action(
            "read",
            "Read public page text first; --backend opencli requests the post and its comments",
            (
                Param("target", "post link or id"),
                Param("comments", f"max comments, 1-{MAX_COMMENTS}", required=False, type=int, default=50),
                Param("sort", "comment order: best, top, new, controversial, old or qa", required=False, default="best"),
            ),
            (("opencli", "_opencli_read"),),
            public_web=("reddit.com/r/", "redd.it/"),
        ),
        Action(
            "subreddit",
            "Posts in a subreddit (hot by default)",
            (
                Param("name", "subreddit name without r/, e.g. python"),
                Param("limit", "max posts", required=False, type=int, default=5),
                Param("sort", "hot, new, top, rising or controversial", required=False, default="hot"),
                Param("time", "for top/controversial: hour, day, week, month, year or all", required=False,
                      default="all"),
            ),
            (("opencli", "_opencli_subreddit"),),
            live_test={"name": "python", "limit": 2},
        ),
        Action(
            "communities",
            "Find communities (subreddits) by keyword, like Reddit's Communities search tab: name, description, "
            "members, weekly visitors and weekly contributions",
            (
                Param("query", "topic or community name to look for"),
                Param("limit", f"max communities, 1-{COMMUNITY_LIMIT}", required=False, type=int, default=10),
            ),
            (("opencli", "_opencli_communities"),),
            live_test={"query": "python", "limit": 2},
        ),
    )

    def can_handle(self, url: str) -> bool:
        from agent_reach.utils.url import host_matches

        return host_matches(url, "reddit.com", "redd.it")

    def validate_params(self, action: str, params: dict) -> None:
        if action == "search":
            _choice(params, "sort", SEARCH_SORTS)
            _choice(params, "time", TIMES)
            params["subreddit"] = _subreddit_name(params.get("subreddit", ""))
        elif action == "read":
            if not 1 <= params["comments"] <= MAX_COMMENTS:
                raise ReachError(BAD_INPUT, f"comments must be from 1 to {MAX_COMMENTS}")
            _choice(params, "sort", COMMENT_SORTS)
        elif action == "subreddit":
            _choice(params, "sort", SUBREDDIT_SORTS)
            _choice(params, "time", TIMES)
            if not _subreddit_name(params["name"]):
                raise ReachError(BAD_INPUT, "missing subreddit name")
        elif action == "communities":
            if not str(params.get("query") or "").strip():
                raise ReachError(BAD_INPUT, "missing query")
            if not 1 <= params["limit"] <= COMMUNITY_LIMIT:
                raise ReachError(BAD_INPUT, f"limit must be from 1 to {COMMUNITY_LIMIT}")

    # ── unified entry backends ──

    def _opencli_search(self, *, query: str, limit: int, timeout: float, sort: str = "relevance",
                        time: str = "all", subreddit: str = "") -> list:
        if not opencli_page_api_available():
            args = ["search", query, "--limit", str(limit), "--sort", sort, "--time", time]
            if subreddit:
                args += ["--subreddit", subreddit]
            return [_post_item(i["raw"]) for i in _reddit(args, timeout)][:limit]
        url = _search_url(query, sort, time, subreddit)
        script = _fill(_SEARCH_JS, limit=limit, query=query, pages=_SEARCH_EXTRA_PAGES, page=url)
        result = _page_eval(url, script, timeout=timeout, mode="reuse")
        if not isinstance(result, dict) or result.get("kind") != "ok":
            raise _page_error(result, "search page")
        rows = [r for r in result.get("rows") or [] if isinstance(r, dict)]
        if not rows:
            if result.get("empty"):
                raise ReachError(NOT_FOUND, "Reddit search found no posts for this query")
            raise ReachError(UPSTREAM_BROKEN, "Reddit's search page returned no readable results")
        return [_post_item(r) for r in rows[:limit]]

    def _opencli_read(self, *, target: str, timeout: float, comments: int = 50, sort: str = "best") -> list:
        pid, page = read_target(target)
        if not opencli_page_api_available():
            return self._adapter_read(pid or str(target).strip(), comments, sort, timeout)
        script = _fill(_READ_JS, post_id=pid, sort=sort, limit=min(500, max(100, comments * 3)), depth=6,
                       comment_chars=_COMMENT_CHARS, selftext_chars=_SELFTEXT_CHARS)
        # A known post id needs only some Reddit page to fetch from; a share link must be followed.
        result = _page_eval(page, script, timeout=timeout, mode="reuse" if pid else "load")
        if not isinstance(result, dict) or result.get("kind") != "ok":
            raise _page_error(result, "post request")
        return [read_item(result, comments=comments, sort=sort)]

    def _adapter_read(self, pid: str, comments: int, sort: str, timeout: float) -> list:
        """OpenCLI's own read; its rows carry no comment count or dates."""
        rows = [i["raw"] for i in _reddit(["read", pid, "--sort", sort, "--limit", str(comments),
                                            "--depth", "3", "--replies", "10"], timeout)]
        post = rows[0] if isinstance(rows[0], dict) else {}
        title, _, rest = str(post.get("text") or "").partition("\n")
        listed = []
        for r in rows[1:]:
            level = re.fullmatch(r"L(\d+)", str(r.get("type") or "")) if isinstance(r, dict) else None
            if level and r.get("author"):  # skips "[+N more replies]" stubs and notices
                listed.append({"author": r["author"], "score": r.get("score"), "depth": int(level.group(1)),
                               "body": re.sub(r"(?m)^ *> ?", "", str(r.get("text") or "")).strip()})
        result = {"post": {"id": pid, "title": title.strip(), "author": post.get("author") or "",
                           "score": post.get("score"), "selftext": rest.strip(),
                           "permalink": f"/comments/{pid}/" if re.fullmatch(r"[a-z0-9]+", pid) else ""},
                  "comments": listed}
        return [read_item(result, comments=comments, sort=sort)]

    def _opencli_subreddit(self, *, name: str, limit: int, timeout: float, sort: str = "hot",
                           time: str = "all") -> list:
        sub = _subreddit_name(name)
        if not opencli_page_api_available():
            args = ["subreddit", sub, "--sort", sort, "--limit", str(limit)]
            if sort in ("top", "controversial"):
                args += ["--time", time]
            return [_post_item(i["raw"]) for i in _reddit(args, timeout)][:limit]
        script = _fill(_SUBREDDIT_JS, limit=limit, name=sub, sort=sort, time=time, chars=_LISTING_TEXT_CHARS)
        # Hot and top come from listing data any Reddit page can fetch; other sorts need the page.
        result = _page_eval(_subreddit_url(sub, sort, time), script, timeout=timeout,
                            mode="reuse" if sort in ("hot", "top") else "load")
        if isinstance(result, dict) and result.get("kind") == "no-subreddit":
            raise ReachError(NOT_FOUND, f"r/{sub} was not found: it does not exist, or is private or banned")
        if not isinstance(result, dict) or result.get("kind") != "ok":
            raise _page_error(result, "subreddit page")
        rows = [r for r in result.get("rows") or [] if isinstance(r, dict)]
        if not rows:
            raise ReachError(NOT_FOUND, f"r/{sub} has no posts in its {sort} listing")
        return [_post_item(r) for r in rows[:limit]]

    def _opencli_communities(self, *, query: str, limit: int, timeout: float) -> list:
        if not opencli_page_api_available():
            raise ReachError(UPSTREAM_BROKEN, "This OpenCLI version cannot run Reddit's community search; "
                             "it needs OpenCLI's Page API (2.1 or later)")
        url = _communities_url(query)
        script = _fill(_COMMUNITIES_JS, limit=limit, query=query, pages=_COMMUNITY_EXTRA_PAGES, page=url,
                       about=_ABOUT_CONCURRENCY, chars=_COMMUNITY_TEXT_CHARS)
        result = _page_eval(url, script, timeout=timeout, mode="reuse")
        if not isinstance(result, dict) or result.get("kind") != "ok":
            raise _page_error(result, "community search page")
        rows = [r for r in result.get("rows") or [] if isinstance(r, dict) and r.get("name")]
        if not rows:
            if result.get("empty"):
                raise ReachError(NOT_FOUND, "Reddit found no communities for this query")
            raise ReachError(UPSTREAM_BROKEN, "Reddit's community search page returned no readable results")
        return [_community_item(r) for r in rows[:limit]]
