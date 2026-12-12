# -*- coding: utf-8 -*-
"""OpenCLI backend: run `opencli <site> ...` in the Agent Reach browser.

OpenCLI (github.com/jackwener/opencli) drives Chrome through a browser-bridge
extension + local daemon. Agent Reach uses one shared, Reach-owned browser profile.
"""

import json

OPENCLI_EXTENSION_ID = "ildkmabpimmkaediidaifkhjpohdnifk"
OPENCLI_EXTENSION_URL = (
    f"https://chromewebstore.google.com/detail/opencli/{OPENCLI_EXTENSION_ID}"
)


def _opencli_error(text: str, login_hint: str, site: str = ""):
    """Turn OpenCLI's YAML error block (printed even with -f json) into a ReachError.

    OpenCLI's own `message` and `help` are passed through unchanged. The code only
    decides Reach's control flow (stop, pause the channel, try the next backend).
    """
    # Node warnings can precede the upstream YAML envelope on stdout. Parse the
    # envelope itself so warnings neither hide error codes nor flood the user.
    import re

    import yaml

    from agent_reach.runtime.result import (
        BAD_INPUT,
        NEED_LOGIN,
        NOT_FOUND,
        PLATFORM_BLOCKED,
        RATE_LIMITED,
        UPSTREAM_BROKEN,
        ReachError,
    )
    start = re.search(r"(?m)^ok: false\s*$", text)
    clean = text[start.start():] if start else text
    try:
        doc = yaml.safe_load(clean)
    except yaml.YAMLError:
        doc = None
    err = (doc or {}).get("error") if isinstance(doc, dict) else None
    err = err if isinstance(err, dict) else {}
    code = str(err.get("code", "")).upper()
    message = str(err.get("message", "") or text.strip() or "OpenCLI failed")[:500]
    upstream_hint = str(err.get("help") or err.get("hint") or "").strip() or None
    low = message.lower()
    if any(w in low for w in ("环境异常", "环境存在异常", "browser environment", "captcha", "验证码", "安全验证", "account_risk")) or code in {"ACCOUNT_RISK", "CAPTCHA_REQUIRED"}:
        return ReachError(PLATFORM_BLOCKED, message, hint=upstream_hint)
    if code in {"RATE_LIMITED", "RATE_LIMIT"} or any(w in low for w in ("http 429", "too many requests", "访问过于频繁")):
        return ReachError(RATE_LIMITED, message)
    if code in {"ARGUMENT", "USAGE", "BAD_INPUT"}:
        # OpenCLI rejected the input itself (e.g. "username must be a valid Twitter/X handle").
        return ReachError(BAD_INPUT, message, hint=upstream_hint)
    if code == "NOT_FOUND" or (code == "EMPTY_RESULT" and (
            re.search(r"\bHTTP (?:404|410)\b", message, re.I)
            # X says "User @name not found" only after a logged-in lookup; other
            # sites (Instagram) also say "not found" when the login is missing.
            or (site == "twitter" and re.search(r"\bnot found\b", upstream_hint or "", re.I)))):
        # EMPTY_RESULT is OpenCLI's "no data / not found" exit; with the site's own
        # 404 it is a definitive answer, not a broken tool (e.g. Reddit
        # "post ... is not accessible (HTTP 404)"). A bare 404 under another code
        # stays ambiguous: Instagram answers 404 when the login is missing.
        return ReachError(NOT_FOUND, message)
    login_words = ("login", "log in", "logged in", "sign in", "http 401", "登录")
    if not re.search(r"\bHTTP 404\b", message, re.I) and (
            "AUTH" in code or "LOGIN" in code or any(w in low for w in login_words)):
        # Upstream would send the user to their own Chrome; Reach logs in in its own browser.
        return ReachError(NEED_LOGIN, message, hint=login_hint or None)
    return ReachError(UPSTREAM_BROKEN, message, hint=upstream_hint)


def opencli_call(site: str, args, *, timeout: float, login_hint: str = ""):
    """One bounded command, using an explicit existing browser binding. No retry."""
    from agent_reach.runtime.browser_binding import environment
    from agent_reach.runtime.run import CommandFailed, run_cmd

    env = environment(site)
    argv = ["opencli", site, *args, "-f", "json"]
    try:
        out = run_cmd(argv, timeout=timeout, env=env)
    except CommandFailed as exc:
        raise _opencli_error(exc.stdout or exc.stderr, login_hint, site) from None
    try:
        data = json.loads(out)
    except ValueError:
        raise _opencli_error(out, login_hint, site) from None
    if isinstance(data, dict) and data.get("ok") is False:
        raise _opencli_error(out, login_hint, site)
    from agent_reach.runtime import browser
    browser.save_session()
    return data


# Runs in Node next to OpenCLI. The page script arrives on stdin so it never
# shows up in process listings or hits argv length limits. One ephemeral
# background tab per call, released afterwards, like an OpenCLI read adapter.
_PAGE_RUNNER = """
import { randomUUID } from 'node:crypto';
const { Page } = await import(process.argv[1]);
const [, , profile, url, site] = process.argv;
let code = '';
for await (const chunk of process.stdin) code += chunk;
const page = new Page(`site:${site}:${randomUUID()}`, undefined, profile, 'background', 'adapter');
let out;
try {
  await page.goto(url);
  let data = await page.evaluate(code);
  if (data && typeof data === 'object' && !Array.isArray(data) && 'session' in data && 'data' in data) data = data.data;
  out = { ok: true, data };
} catch (error) {
  out = { ok: false, error: { code: String(error?.code || ''), message: String(error?.message || error) } };
} finally {
  await page.closeWindow?.().catch(() => {});
}
process.stdout.write(JSON.stringify(out));
"""


def _page_module():
    """(node, OpenCLI's Page API module), the module None when this OpenCLI lacks it (public export `./browser/page`)."""
    from pathlib import Path

    from agent_reach.runtime import bridge

    argv, _ = bridge.launch_spec()
    module = Path(argv[-1]).parent / "browser" / "page.js"
    return argv[0], (module if module.is_file() else None)


def opencli_page_api_available() -> bool:
    """True when `opencli_page_eval` can run with the installed OpenCLI."""
    from agent_reach.runtime.result import ReachError

    try:
        return _page_module()[1] is not None
    except ReachError:
        return False


def opencli_page_eval(site: str, url: str, script: str, *, timeout: float, login_hint: str = ""):
    """Open `url` in the Agent Reach browser and return what `script` evaluates to there.

    For when an OpenCLI adapter's own request path is blocked but the page
    itself still loads for the logged-in browser. Uses OpenCLI's public Page
    API (the same Browser Bridge an adapter gets); `script` is one JS
    expression, typically an async IIFE that returns plain JSON data.
    """
    from agent_reach.runtime.browser_binding import environment
    from agent_reach.runtime.result import NEED_SETUP, ReachError
    from agent_reach.runtime.run import CommandFailed, run_cmd

    env = environment(site)
    node, module = _page_module()
    if module is None:
        raise ReachError(NEED_SETUP, "This OpenCLI version does not expose its Page API")
    cmd = [node, "--input-type=module", "-e", _PAGE_RUNNER, module.as_uri(), env["OPENCLI_PROFILE"], url, site]
    try:
        out = run_cmd(cmd, timeout=timeout, env=env, label="opencli", input_data=script)
    except CommandFailed as exc:
        raise _opencli_error(exc.stdout or exc.stderr, login_hint, site) from None
    try:
        data = json.loads(out)
    except ValueError:
        raise _opencli_error(out, login_hint, site) from None
    if not isinstance(data, dict) or data.get("ok") is not True:
        # JSON is YAML, so the runner's error object goes through the same mapping as adapters'.
        raise _opencli_error(json.dumps(data if isinstance(data, dict) else {"ok": False}), login_hint, site)
    from agent_reach.runtime import browser
    browser.save_session()
    return data.get("data")


def opencli_items(rows) -> list:
    """Map OpenCLI result rows to unified items, keeping each row in `raw`."""
    from agent_reach.runtime.result import make_item, unix_to_iso

    if isinstance(rows, dict):
        # OpenCLI 2.0 wraps rows as {ok, data: [...]}; an empty list means no rows, not one row.
        listed = next((rows[k] for k in ("items", "data") if isinstance(rows.get(k), list)), None)
        rows = listed if listed is not None else (rows.get("items") or rows.get("data") or [rows])
    items = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue

        def pick(*keys):
            for k in keys:
                v = r.get(k)
                if isinstance(v, dict):
                    v = v.get("nickname") or v.get("name") or v.get("username")
                if v not in (None, ""):
                    return str(v)
            return None

        items.append(
            make_item(
                title=pick("title", "name"),
                url=pick("url", "link", "note_url"),
                author=pick("author", "user", "nickname", "username"),
                published_at=(
                    unix_to_iso(r.get("created_utc"))
                    if isinstance(r.get("created_utc"), (int, float))
                    else pick("published_at", "created_at", "time", "date")
                ),
                text=pick("content", "text", "desc", "description", "body"),
                raw=r,
            )
        )
    return items


def export_site_cookies(profile: str, domain: str) -> list:
    """Read one site's cookies through the official existing Browser Bridge API."""
    from pathlib import Path

    from agent_reach.runtime import bridge
    from agent_reach.runtime.result import NEED_SETUP, ReachError
    from agent_reach.runtime.run import run_cmd
    bridge.require_running()
    argv, _ = bridge.launch_spec()
    module = Path(argv[-1]).parent / "browser" / "page.js"
    if not module.is_file():
        raise ReachError(NEED_SETUP, "This OpenCLI version does not expose its Page cookie API")
    script = (f"import {{Page}} from {json.dumps(module.as_uri())};"
              "const page=new Page('reach-site-session',undefined,process.argv[1]);"
              "console.log(JSON.stringify(await page.getCookies({domain:process.argv[2]})));")
    try:
        result = json.loads(run_cmd([argv[0], "--input-type=module", "-e", script, profile, domain], timeout=15))
    except (ReachError, ValueError):
        # Never include upstream output here: it may contain credentials.
        raise ReachError(NEED_SETUP, "The existing browser could not share this site's login") from None
    return result if isinstance(result, list) else []
