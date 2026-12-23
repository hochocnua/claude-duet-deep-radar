#!/usr/bin/env python3
"""
Claude Guest Pass 7-Day Pro 24/7 Deep Worker v3.5 (Google Colab AI Ultra & GitHub Actions)
- Strictly accepts https://claude.ai/referral/<token> and https://claude.ai/invite/<token>.
- Hard blocks duet-invite, r/ClaudeDuet, reserved paths, and deal/coupon/resale spam.
- Supports Official X API v2 (X_BEARER_TOKEN) with persistent since_id cache in .radar-cache/x_state.json.
- Also sweeps Reddit OAuth / old.reddit.com / ArcticShift fallback, Yahoo! Realtime, HN Algolia, GitHub Issues.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html as html_lib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import requests  # type: ignore
except Exception:
    requests = None

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ICT_TZ = timezone(timedelta(hours=7))

RESERVED_TOKENS = {
    "terms",
    "help",
    "faq",
    "login",
    "pricing",
    "about",
    "settings",
    "redeem",
    "privacy",
    "legal",
    "passes",
    "duet",
    "new",
    "chat",
}
URL_TOKEN_RE = re.compile(r"https?://[^\s\"'<>()\[\]]+", re.IGNORECASE)
GUEST_PASS_PATH_RE = re.compile(r"^/(referral|invite)/([A-Za-z0-9_-]{6,64})/?$", re.IGNORECASE)
DEAL_OR_SPAM_RE = re.compile(
    r"\b(coupon|promo\s*code|discount\s*code|deal\s*site|referral\s*farm|costgoat|planparrain|"
    r"buy\s+claude|sell(?:ing)?\s+(?:claude|pass|invite|account)|for\s+\$\d|cheap\s+claude|"
    r"dm\s+for\s+price|whatsapp|t\.me/|telegram\s+channel|affiliate|cashback|use\s+my\s+link\s+for\s+\$)\b",
    re.IGNORECASE,
)
TCO_RE = re.compile(r"https://t\.co/[A-Za-z0-9]+")
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>([\s\S]*?)</script>')

REJECT_OFFER_RE = re.compile(
    r"\b(anyone\s+(have|got|sitting)|does\s+anyone|can\s+i\s+get|could\s+anyone|"
    r"looking\s+for|need\s+a\b|pls|please\s+send|dm\s+me\s+a\b|"
    r"how\s+to\s+(get|use|share)|all\s+gone|all\s+claimed|no\s+more\s+left|"
    r"out\s+of\s+passes|already\s+claimed|expired)\b",
    re.IGNORECASE,
)
HOLIDAY_SURGE_END_UTC = datetime(2027, 1, 4, 1, 0, 0, tzinfo=timezone.utc)  # 2027-01-04 08:00 ICT


def is_holiday_surge_active() -> bool:
    return datetime.now(timezone.utc) < HOLIDAY_SURGE_END_UTC


GENUINE_OFFER_RE = re.compile(
    r"\b(?:(?:i\s+(?:have|got|still\s+have)|i['’]?ve\s+got|still\s+have|got|giving\s+away|"
    r"happy\s+to\s+share|have\s+[1-3]|spare|extra|unused)\b[^.!?\n]{0,80}\b"
    r"(?:(?:extra|holiday)\s+)?(?:guest\s+pass(?:es)?|claude\s+(?:pro|code)\s+(?:trial|pass(?:es)?|referral|invite)|"
    r"7[- ]day\s+(?:pro\s+)?(?:trial|pass)|referral\s+link(?:s)?)|"
    r"(?:christmas|holiday)\s+gift\b[^.!?\n]{0,60}\b(?:claude|pro|pass(?:es)?|trial|referral|invite)|"
    r"(?:i\s+(?:have|got|still\s+have)|i['’]?ve\s+got|giving\s+away|happy\s+to\s+share|spare|extra|unused)"
    r"\b[^.!?\n]{0,80}/passes\b|"
    r"(?:dm|pm|message|reply|comment)\b[^.!?\n]{0,60}\b(?:for|if\s+you\s+want|to\s+get)\b"
    r"[^.!?\n]{0,50}(?:guest\s+pass(?:es)?|/passes|referral|invite))\b",
    re.IGNORECASE,
)

DEFAULT_WATCHLIST = {
    "subreddits": ["ClaudeCode", "ClaudeAI", "Anthropic", "claude"],
    "active_megathreads": [],
    "yahoo_realtime_queries": [
        '"claude.ai/referral/"',
        '"claude.ai/invite/"',
        '"Claude" "guest pass"',
    ],
    "skool_urls": [],
    "telegram_web_channels": [],
    "dev_null_urls": [],
}

DEFAULT_REDDIT_UA = "web:guest-pass-radar-deep:v3.5 (by /u/duet_radar_bot)"
_reddit_token_lock = threading.Lock()
_reddit_token_cache: dict[str, Any] = {"token": "", "expires_at": 0.0}


def now_ict_iso() -> str:
    return datetime.now(ICT_TZ).isoformat(timespec="seconds")


def now_ict_clock() -> str:
    return datetime.now(ICT_TZ).strftime("%Y-%m-%d %H:%M:%S")


def get_secret(name: str, default: str = "") -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    try:
        from google.colab import userdata  # type: ignore

        v = userdata.get(name)
        if v:
            return str(v).strip()
    except Exception:
        pass
    return default


def unescape_url_text(raw: str) -> str:
    return (
        str(raw or "")
        .replace("&amp;", "&")
        .replace("\\/", "/")
        .replace("\\_", "_")
        .replace("\\-", "-")
        .replace("%2F", "/")
        .replace("%2f", "/")
        .replace("%3F", "?")
        .replace("%3f", "?")
        .replace("%3D", "=")
        .replace("%3d", "=")
    )


def has_deal_or_spam_signals(text: str) -> bool:
    if not text:
        return False
    cleaned = str(text).replace("\\_", "_").replace("\\-", "-")
    return bool(DEAL_OR_SPAM_RE.search(cleaned))


def validate_guest_pass_url(raw_url: str) -> dict[str, Any]:
    if not raw_url:
        return {"valid": False, "reason": "EMPTY_URL"}
    cleaned = re.sub(r"[.,!?;:)\s>\"'\]]+$", "", unescape_url_text(raw_url).strip())
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except Exception:
        return {"valid": False, "reason": "INVALID_URL"}
    if parsed.scheme.lower() != "https":
        return {"valid": False, "reason": "INVALID_PROTOCOL"}
    if (parsed.hostname or "").lower() != "claude.ai":
        return {"valid": False, "reason": "INVALID_HOSTNAME"}
    if re.match(r"^/duet-invite(/|$)", parsed.path, re.IGNORECASE):
        return {"valid": False, "reason": "EXCLUDED_DUET_INVITE_NON_VN"}
    m = GUEST_PASS_PATH_RE.match(parsed.path)
    if not m:
        return {"valid": False, "reason": "INVALID_PATH"}
    link_type = m.group(1).lower()
    code = m.group(2)
    if code.lower() in RESERVED_TOKENS:
        return {"valid": False, "reason": "RESERVED_TOKEN"}
    return {
        "valid": True,
        "link_type": link_type,
        "code": code,
        "url": f"https://claude.ai/{link_type}/{code}",
    }


def extract_direct_invite_urls(text: str) -> list[dict[str, str]]:
    if not text:
        return []
    cleaned = unescape_url_text(text)
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in URL_TOKEN_RE.finditer(cleaned):
        res = validate_guest_pass_url(m.group(0))
        if not res.get("valid") or res["code"] in seen:
            continue
        seen.add(res["code"])
        out.append({"code": res["code"], "link_type": res["link_type"], "url": res["url"]})
    return out


def extract_location_from_tco_html(html_text: str) -> str:
    if not html_text:
        return ""

    def _unescape(u: str) -> str:
        return (
            html_lib.unescape(str(u or "").strip())
            .replace("\\/", "/")
            .replace("\\u002f", "/")
            .replace("\\u002F", "/")
        )

    m_meta = re.search(
        r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]+content=["'][^"']*url=["']?([^"'>\s]+)""",
        html_text,
        re.IGNORECASE,
    ) or re.search(
        r"""content=["'][^"']*url=["']?([^"'>\s]+)["'][^>]+http-equiv=["']?refresh""",
        html_text,
        re.IGNORECASE,
    )
    if m_meta and m_meta.group(1):
        return _unescape(m_meta.group(1))

    m_js = re.search(r"""location\.replace\(\s*["']([^"']+)["']\s*\)""", html_text, re.IGNORECASE)
    if m_js and m_js.group(1):
        return _unescape(m_js.group(1))

    m_title = re.search(r"<title>\s*(https?://[^<\s]+)\s*</title>", html_text, re.IGNORECASE)
    if m_title and m_title.group(1):
        return _unescape(m_title.group(1))

    return ""


def is_genuine_offer_without_link(text: str, assume_claude_context: bool = False) -> bool:
    if not text or len(text) > 1500:
        return False
    cleaned = unescape_url_text(text)
    if re.search(r"duet-invite|\bclaude\s+duet\b|\bduet\b", cleaned, re.IGNORECASE):
        return False
    if extract_direct_invite_urls(cleaned):
        return False
    if has_deal_or_spam_signals(cleaned):
        return False
    if not assume_claude_context and not re.search(r"\b(claude|anthropic)\b|/passes\b", cleaned, re.IGNORECASE):
        return False
    if REJECT_OFFER_RE.search(cleaned):
        return False
    return bool(GENUINE_OFFER_RE.search(cleaned))


def max_snowflake_id(a: str | None, b: str | None) -> str | None:
    sa = str(a or "").strip()
    sb = str(b or "").strip()
    if not sa.isdigit():
        return sb if sb.isdigit() else None
    if not sb.isdigit():
        return sa
    return sb if int(sb) > int(sa) else sa


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_json_safe(path: Path, fallback: Any) -> Any:
    try:
        if path.exists() and path.stat().st_size > 0:
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return fallback


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpClient:
    """Thread-safe HTTP client using per-thread requests.Session or urllib fallback."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _get_session(self):
        if not requests:
            return None
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": UA})
            self._local.session = sess
        return sess

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        form_data: dict[str, str] | None = None,
        timeout: float = 8.0,
        allow_redirects: bool = True,
    ) -> tuple[int, str, dict[str, str]]:
        hdrs = {"User-Agent": UA, **(headers or {})}
        sess = self._get_session()
        if sess is not None:
            try:
                r = sess.request(
                    method=method,
                    url=url,
                    headers=hdrs,
                    json=json_body,
                    data=form_data,
                    timeout=timeout,
                    allow_redirects=allow_redirects,
                )
                return r.status_code, r.text, {k.lower(): v for k, v in r.headers.items()}
            except Exception:
                return 0, "", {}

        data_bytes = None
        if json_body is not None:
            data_bytes = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif form_data is not None:
            data_bytes = urllib.parse.urlencode(form_data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        req = urllib.request.Request(url, data=data_bytes, headers=hdrs, method=method)
        opener = (
            urllib.request.build_opener()
            if allow_redirects
            else urllib.request.build_opener(_NoRedirectHandler())
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, body, {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as he:
            try:
                body = he.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            return he.code, body, {k.lower(): v for k, v in (he.headers or {}).items()}
        except Exception:
            return 0, "", {}


def get_reddit_access_token(
    http: HttpClient, client_id: str, client_secret: str, user_agent: str
) -> str:
    if not client_id or not client_secret:
        return ""
    now = time.time()
    with _reddit_token_lock:
        if _reddit_token_cache["token"] and now < float(_reddit_token_cache["expires_at"]) - 60.0:
            return str(_reddit_token_cache["token"])
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    code, txt, _ = http.request(
        "POST",
        "https://www.reddit.com/api/v1/access_token",
        headers={"Authorization": f"Basic {basic}", "User-Agent": user_agent},
        form_data={"grant_type": "client_credentials"},
        timeout=8.0,
    )
    if code != 200 or not txt:
        return ""
    try:
        j = json.loads(txt)
        tok = str(j.get("access_token") or "").strip()
        if not tok:
            return ""
        ttl = max(60.0, min(3500.0, float(j.get("expires_in") or 3600)))
        with _reddit_token_lock:
            _reddit_token_cache["token"] = tok
            _reddit_token_cache["expires_at"] = time.time() + ttl
        return tok
    except Exception:
        return ""


def score_dm_lead_with_gemini(
    http: HttpClient, api_key: str, lead: dict[str, Any]
) -> tuple[int, str]:
    if not api_key:
        return 8, lead.get("snippet", "")[:160].replace("\n", " ")

    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={urllib.parse.quote(api_key)}"
    )
    prompt = (
        "Assess whether this social post is a GENUINE, ACTIVE giveaway offering 1-3 "
        "Claude Pro 7-day Guest Pass referral links (/passes) (score 8-10), vs someone begging/asking, "
        "Claude Duet invites, coupon/resale spam, or already claimed (score 1-4).\n"
        f"Platform: {lead.get('platform')}\n"
        f"Author: {lead.get('author')}\n"
        f"Post: {lead.get('snippet', '')[:600]}\n\n"
        'Return strict JSON only: {"score": <int 1..10>, "vi_summary": "<1 concise Vietnamese sentence>"}'
    )
    status, text, _ = http.request(
        "POST",
        endpoint,
        json_body={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
        },
        timeout=10.0,
    )
    if status != 200 or not text:
        return 8, lead.get("snippet", "")[:160].replace("\n", " ")
    try:
        parsed = json.loads(text)
        raw_reply = parsed["candidates"][0]["content"]["parts"][0]["text"]
        res = json.loads(raw_reply)
        score = int(res.get("score", 5))
        summary = str(res.get("vi_summary") or lead.get("snippet", "")[:160]).strip()
        return score, summary
    except Exception:
        return 8, lead.get("snippet", "")[:160].replace("\n", " ")


def run_once(
    http: HttpClient,
    cloud_url: str,
    sync_secret: str,
    gemini_key: str,
    cache_dir: Path | None,
    tco_cache: dict[str, str],
    scored_dm_urls: set[str],
    dry_run: bool = False,
    no_ledger_backup: bool = False,
) -> dict[str, Any]:
    auth_headers = {"Authorization": f"Bearer {sync_secret}"}
    st_code, st_body, _ = http.request("GET", f"{cloud_url}/api/state", headers=auth_headers, timeout=12.0)
    if st_code != 200:
        raise RuntimeError(f"GET /api/state failed HTTP {st_code}")
    state_json = json.loads(st_body)
    known_links: dict[str, Any] = state_json.get("ledger", {}).get("links", {})
    wl = state_json.get("watchlist") or DEFAULT_WATCHLIST
    existing_dm_urls = {d.get("url") for d in (state_json.get("dm_leads") or []) if d.get("url")}

    candidates: list[dict[str, str]] = []
    offer_leads: list[dict[str, Any]] = []
    pending_tco: list[dict[str, str]] = []
    tco_lock = threading.Lock()
    tco_dirty = False
    now_ms = time.time() * 1000.0

    # Prepare all Guest Pass v3.5 fetch tasks cleanly (block r/ClaudeDuet & duet-invite)
    raw_subs = wl.get("subreddits") or DEFAULT_WATCHLIST["subreddits"]
    subs = [s for s in raw_subs if str(s or "").strip().lower() not in ("claudeduet", "chatgpt", "singularity")] or DEFAULT_WATCHLIST["subreddits"]
    yahoo_queries = list(wl.get("yahoo_realtime_queries") or DEFAULT_WATCHLIST["yahoo_realtime_queries"])
    if is_holiday_surge_active() and '"Claude" "extra guest pass"' not in yahoo_queries:
        yahoo_queries.append('"Claude" "extra guest pass"')

    x_bearer = get_secret("X_BEARER_TOKEN")
    x_state_path = cache_dir / "x_state.json" if cache_dir else None
    x_state: dict[str, Any] = load_json_safe(x_state_path, {}) if x_state_path else {}
    x_state_dirty = False

    reddit_cid = get_secret("REDDIT_CLIENT_ID")
    reddit_csec = get_secret("REDDIT_CLIENT_SECRET")
    reddit_ua = get_secret("REDDIT_USER_AGENT", DEFAULT_REDDIT_UA) or DEFAULT_REDDIT_UA
    reddit_token = (
        get_reddit_access_token(http, reddit_cid, reddit_csec, reddit_ua)
        if reddit_cid and reddit_csec
        else ""
    )

    tasks: list[tuple[str, str, Any]] = []
    if x_bearer:
        x_hdrs = {"Authorization": f"Bearer {x_bearer}", "Accept": "application/json"}
        now_utc = datetime.now(timezone.utc)
        start_direct = (now_utc - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        start_dm = (now_utc - timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        q_direct = '("claude.ai/referral/" OR "claude.ai/invite/" OR url:"claude.ai/referral" OR url:"claude.ai/invite") -duet-invite -"Claude Duet" -coupon -promo -deal -sell -buy -is:retweet'
        q_dm = '(("Claude" OR "Claude Code" OR "Claude Pro") ("guest pass" OR "extra guest pass" OR "holiday" OR "/passes" OR "7-day trial" OR "free week of Pro") ("DM me" OR "spare" OR "giving away" OR "3 passes" OR "passes left" OR "happy to share")) -duet -"Claude Duet" -sell -buy -coupon -is:retweet'
        direct_since = x_state.get("direct_since_id")
        dm_since = x_state.get("dm_since_id")
        u_direct = (
            f"https://api.x.com/2/tweets/search/recent?query={urllib.parse.quote(q_direct)}"
            "&max_results=20&tweet.fields=created_at,entities,author_id&expansions=author_id&user.fields=username"
            + (f"&since_id={urllib.parse.quote(str(direct_since))}" if direct_since else f"&start_time={urllib.parse.quote(start_direct)}")
        )
        u_dm = (
            f"https://api.x.com/2/tweets/search/recent?query={urllib.parse.quote(q_dm)}"
            "&max_results=20&tweet.fields=created_at,entities,author_id&expansions=author_id&user.fields=username"
            + (f"&since_id={urllib.parse.quote(str(dm_since))}" if dm_since else f"&start_time={urllib.parse.quote(start_dm)}")
        )
        tasks.append(("x_v2", u_direct, {"headers": x_hdrs, "variant": "direct"}))
        tasks.append(("x_v2", u_dm, {"headers": x_hdrs, "variant": "dm_leads"}))

    if reddit_token:
        oauth_hdrs = {"Authorization": f"bearer {reddit_token}", "User-Agent": reddit_ua}
        for ro_url in (
            "https://oauth.reddit.com/r/ClaudeCode+ClaudeAI+Anthropic/search?q=(claude.ai%2Freferral+OR+claude.ai%2Finvite+OR+%22guest+pass%22+OR+%22%2Fpasses%22)&sort=new&t=day&restrict_sr=1&limit=25&raw_json=1",
            "https://oauth.reddit.com/r/ClaudeCode/new?limit=20&raw_json=1",
            "https://oauth.reddit.com/r/ClaudeCode/comments?limit=30&raw_json=1",
        ):
            tasks.append(("reddit_oauth", ro_url, {"headers": oauth_hdrs}))

    for sub in subs:
        for kind, limit in (("comments", 25), ("posts", 15)):
            u = (
                f"https://arctic-shift.photon-reddit.com/api/{kind}/search"
                f"?subreddit={urllib.parse.quote(sub)}&limit={limit}&sort=desc"
            )
            tasks.append(("arctic_sub", u, {"sub": sub, "kind": kind}))
    for q in yahoo_queries:
        u = f"https://search.yahoo.co.jp/realtime/search?p={urllib.parse.quote(q)}&ei=UTF-8"
        tasks.append(("yahoo", u, {"query": q}))
    for hn_u in (
        "https://hn.algolia.com/api/v1/search_by_date?query=%22claude.ai/referral%22&hitsPerPage=10",
        "https://hn.algolia.com/api/v1/search_by_date?query=%22claude.ai/invite%22&hitsPerPage=10",
    ):
        tasks.append(("hn", hn_u, {}))
    for gh_u in (
        "https://api.github.com/search/issues?q=%22claude.ai/referral%22&sort=created&order=desc&per_page=10",
        "https://api.github.com/search/issues?q=%22claude.ai/invite%22&sort=created&order=desc&per_page=10",
    ):
        tasks.append(
            (
                "github_issues",
                gh_u,
                {"headers": {"User-Agent": "guest-pass-radar-deep/3.5", "Accept": "application/vnd.github+json"}},
            )
        )

    def _do_fetch(task: tuple[str, str, Any]):
        kind_tag, url, meta_info = task
        extra_hdrs = meta_info.get("headers") if isinstance(meta_info, dict) else None
        code, txt, _ = http.request("GET", url, headers=extra_hdrs, timeout=8.0)
        return kind_tag, meta_info, code, txt

    results = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_do_fetch, t) for t in tasks]
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                pass

    # Parse all fetched payloads
    for kind_tag, meta_info, code, txt in results:
        if code != 200 or not txt:
            continue

        if kind_tag == "x_v2":
            variant = meta_info.get("variant", "direct")
            try:
                j = json.loads(txt)
            except Exception:
                continue
            newest_id = (j.get("meta") or {}).get("newest_id")
            if newest_id:
                skey = "direct_since_id" if variant == "direct" else "dm_since_id"
                merged_id = max_snowflake_id(x_state.get(skey), newest_id)
                if merged_id and merged_id != x_state.get(skey):
                    x_state[skey] = merged_id
                    x_state_dirty = True
            user_map = {u.get("id"): u.get("username") for u in ((j.get("includes") or {}).get("users") or [])}
            for t in j.get("data") or []:
                uname = user_map.get(t.get("author_id"))
                handle = f"@{uname}" if uname else "X-User"
                tweet_url = f"https://x.com/{uname}/status/{t['id']}" if uname and t.get("id") else "https://x.com"
                created_iso = str(t.get("created_at") or now_ict_iso())
                raw_text = str(t.get("text") or "")
                for uobj in ((t.get("entities") or {}).get("urls") or []):
                    expanded = str(uobj.get("expanded_url") or uobj.get("unwound_url") or "")
                    uhits = extract_direct_invite_urls(expanded)
                    for hit in uhits:
                        candidates.append({
                            **hit,
                            "sender": handle,
                            "platform": "X Live API v2 (GH)",
                            "source_url": tweet_url,
                            "first_seen": created_iso,
                            "raw_text": f"{raw_text}\n{expanded}",
                        })
                    raw_u = str(uobj.get("url") or "")
                    if not uhits and raw_u.startswith("https://t.co/"):
                        pending_tco.append({"tco_url": raw_u, "author": handle, "tweet_url": tweet_url, "first_seen": created_iso, "raw_text": raw_text})
                for hit in extract_direct_invite_urls(raw_text):
                    candidates.append({
                        **hit,
                        "sender": handle,
                        "platform": "X Live API v2 (GH)",
                        "source_url": tweet_url,
                        "first_seen": created_iso,
                        "raw_text": raw_text,
                    })
                if is_genuine_offer_without_link(raw_text):
                    offer_leads.append({
                        "platform": "X",
                        "author": handle,
                        "snippet": raw_text,
                        "url": tweet_url,
                        "created_at": created_iso,
                    })

        elif kind_tag in ("reddit_oauth", "old_reddit"):
            try:
                children = (json.loads(txt).get("data") or {}).get("children") or []
            except Exception:
                continue
            for child in children:
                d = (child or {}).get("data") or {}
                sub = str(d.get("subreddit") or meta_info.get("sub") or "ClaudeCode")
                if sub.lower() == "claudeduet":
                    continue
                author = str(d.get("author") or "unknown")
                permalink = (
                    f"https://www.reddit.com{d['permalink']}"
                    if d.get("permalink")
                    else f"https://www.reddit.com/r/{sub}/"
                )
                cu = d.get("created_utc")
                created_iso = datetime.fromtimestamp(cu, tz=timezone.utc).isoformat() if cu else now_ict_iso()
                body = d["body"] if "body" in d and d["body"] is not None else f"{d.get('title','')}\n{d.get('selftext','')}"
                plat_label = f"Reddit OAuth r/{sub}" if kind_tag == "reddit_oauth" else f"Reddit old r/{sub}"
                for hit in extract_direct_invite_urls(body):
                    candidates.append({
                        **hit,
                        "sender": f"u/{author}",
                        "platform": plat_label,
                        "source_url": permalink,
                        "first_seen": created_iso,
                        "raw_text": body,
                    })
                age_hours = (now_ms - cu * 1000.0) / 3600000.0 if cu else 99.0
                if age_hours <= 3.0 and is_genuine_offer_without_link(body, assume_claude_context=True):
                    offer_leads.append({
                        "platform": f"Reddit r/{sub}",
                        "author": f"u/{author}",
                        "snippet": body,
                        "url": permalink,
                        "created_at": created_iso,
                    })

        elif kind_tag == "arctic_sub":
            sub = meta_info["sub"]
            rk = meta_info["kind"]
            try:
                rows = json.loads(txt).get("data") or []
            except Exception:
                continue
            for row in rows:
                body = row.body if hasattr(row, "body") else (row.get("body") if rk == "comments" else f"{row.get('title','')}\n{row.get('selftext','')}")
                permalink = (
                    f"https://www.reddit.com{row['permalink']}"
                    if row.get("permalink")
                    else f"https://www.reddit.com/r/{sub}/"
                )
                cu = row.get("created_utc")
                created_iso = datetime.fromtimestamp(cu, tz=timezone.utc).isoformat() if cu else now_ict_iso()
                for hit in extract_direct_invite_urls(body):
                    candidates.append({
                        **hit,
                        "sender": f"u/{row.get('author', 'unknown')}",
                        "platform": f"Reddit r/{sub}",
                        "source_url": permalink,
                        "first_seen": created_iso,
                    })
                age_hours = (now_ms - cu * 1000.0) / 3600000.0 if cu else 99.0
                if age_hours <= 3.0 and is_genuine_offer_without_link(body):
                    offer_leads.append({
                        "platform": f"Reddit r/{sub}",
                        "author": f"u/{row.get('author', 'unknown')}",
                        "snippet": body,
                        "url": permalink,
                        "created_at": created_iso,
                    })

        elif kind_tag == "arctic_mt":
            mt_id = meta_info["mt_id"]
            mt_url = meta_info["mt_url"]
            try:
                rows = json.loads(txt).get("data") or []
            except Exception:
                continue
            for row in rows:
                body = row.get("body") or ""
                permalink = f"https://www.reddit.com{row['permalink']}" if row.get("permalink") else mt_url
                cu = row.get("created_utc")
                created_iso = datetime.fromtimestamp(cu, tz=timezone.utc).isoformat() if cu else now_ict_iso()
                for hit in extract_direct_invite_urls(body):
                    candidates.append({
                        **hit,
                        "sender": f"u/{row.get('author', 'unknown')}",
                        "platform": f"Reddit Megathread ({mt_id})",
                        "source_url": permalink,
                        "first_seen": created_iso,
                    })
                age_hours = (now_ms - cu * 1000.0) / 3600000.0 if cu else 99.0
                if age_hours <= 3.0 and is_genuine_offer_without_link(body):
                    offer_leads.append({
                        "platform": "Reddit Megathread",
                        "author": f"u/{row.get('author', 'unknown')}",
                        "snippet": body,
                        "url": permalink,
                        "created_at": created_iso,
                    })

        elif kind_tag == "yahoo":
            m = NEXT_DATA_RE.search(txt)
            if not m:
                continue
            try:
                entries = (
                    json.loads(m.group(1))
                    .get("props", {})
                    .get("pageProps", {})
                    .get("pageData", {})
                    .get("timeline", {})
                    .get("entry")
                    or []
                )
            except Exception:
                continue
            for e in entries:
                author = f"@{e['screenName']}" if e.get("screenName") else "X-User"
                tweet_url = e.get("url") or (
                    f"https://x.com/{e['screenName']}/status/{e['id']}"
                    if e.get("screenName") and e.get("id")
                    else "https://search.yahoo.co.jp/realtime"
                )
                ca = e.get("createdAt")
                created_iso = datetime.fromtimestamp(ca, tz=timezone.utc).isoformat() if ca else now_ict_iso()
                raw_text = re.sub(r"START\s+|\s+END", " ", e.get("displayText") or "")

                for uobj in e.get("urls") or []:
                    expanded = uobj.get("expandedUrl") or ""
                    uobj_hits = extract_direct_invite_urls(expanded)
                    for hit in uobj_hits:
                        candidates.append({
                            **hit,
                            "sender": author,
                            "platform": "X (Yahoo Realtime)",
                            "source_url": tweet_url,
                            "first_seen": created_iso,
                        })
                    t_u = str(uobj.get("url") or "")
                    if (
                        not uobj_hits
                        and t_u.startswith("https://t.co/")
                        and (
                            not expanded
                            or re.search(r"claude\.ai/(referral|invite)|bit\.ly|tinyurl|t\.co", expanded, re.IGNORECASE)
                        )
                    ):
                        pending_tco.append({
                            "tco_url": t_u,
                            "author": author,
                            "tweet_url": tweet_url,
                            "first_seen": created_iso,
                        })

                for tco_m in TCO_RE.finditer(raw_text):
                    pending_tco.append({
                        "tco_url": tco_m.group(0),
                        "author": author,
                        "tweet_url": tweet_url,
                        "first_seen": created_iso,
                    })

                age_hours = (now_ms - ca * 1000.0) / 3600000.0 if ca else 99.0
                if age_hours <= 3.0 and is_genuine_offer_without_link(raw_text):
                    offer_leads.append({
                        "platform": "X",
                        "author": author,
                        "snippet": raw_text,
                        "url": tweet_url,
                        "created_at": created_iso,
                    })

        elif kind_tag == "direct":
            plat = meta_info["platform"]
            page_url = meta_info["page_url"]
            for hit in extract_direct_invite_urls(txt):
                candidates.append({
                    **hit,
                    "sender": plat,
                    "platform": plat,
                    "source_url": page_url,
                    "first_seen": now_ict_iso(),
                })

        elif kind_tag == "hn":
            try:
                for h in json.loads(txt).get("hits") or []:
                    blob = "\n".join(str(h.get(k) or "") for k in ("title", "url", "comment_text", "story_text"))
                    src = f"https://news.ycombinator.com/item?id={h.get('objectID', '')}"
                    for hit in extract_direct_invite_urls(blob):
                        candidates.append({
                            **hit,
                            "sender": str(h.get("author") or "HN"),
                            "platform": "HackerNews",
                            "source_url": src,
                            "first_seen": str(h.get("created_at") or now_ict_iso()),
                        })
            except Exception:
                pass

        elif kind_tag == "github_issues":
            try:
                for item in json.loads(txt).get("items") or []:
                    blob = f"{item.get('title') or ''}\n{item.get('body') or ''}"
                    src = str(item.get("html_url") or "https://github.com/search?q=claude.ai%2Freferral")
                    user_login = ((item.get("user") or {}).get("login")) or ""
                    sender = f"gh/{user_login}" if user_login else "GitHub"
                    for hit in extract_direct_invite_urls(blob):
                        candidates.append({
                            **hit,
                            "sender": sender,
                            "platform": "GitHub Issues",
                            "source_url": src,
                            "first_seen": str(item.get("created_at") or now_ict_iso()),
                        })
            except Exception:
                pass

    # Concurrent resolution of up to 40 uncached (or empty-legacy) t.co shortlinks
    uncached_tcos = list({item["tco_url"] for item in pending_tco if not tco_cache.get(item["tco_url"])})[:40]
    if uncached_tcos:
        def _resolve_one(tu: str) -> tuple[str, str]:
            st_c, tx_c, hdrs = http.request(
                "GET",
                tu,
                headers={"User-Agent": "curl/8.7.1"},
                timeout=6.0,
                allow_redirects=False,
            )
            loc = hdrs.get("location", "") if st_c in (301, 302, 303, 307, 308) else ""
            if not loc and st_c == 200 and tx_c:
                loc = extract_location_from_tco_html(tx_c)
            return tu, loc

        with ThreadPoolExecutor(max_workers=8) as pool:
            for fut in as_completed([pool.submit(_resolve_one, tu) for tu in uncached_tcos]):
                try:
                    tu, loc = fut.result()
                    if loc:
                        with tco_lock:
                            tco_cache[tu] = loc
                            tco_dirty = True
                except Exception:
                    pass

    for item in pending_tco:
        loc = tco_cache.get(item["tco_url"], "")
        if not loc:
            continue
        for hit in extract_direct_invite_urls(loc):
            candidates.append({
                **hit,
                "sender": item["author"],
                "platform": "X (Yahoo t.co)",
                "source_url": item["tweet_url"],
                "first_seen": item["first_seen"],
            })

    # Deduplicate NEW codes, filter deal/resale spam & push to Cloudflare /api/sync with alert_new=True
    new_links_payload: dict[str, Any] = {}
    for c in candidates:
        code = c["code"]
        if code in known_links or code in new_links_payload:
            continue
        if has_deal_or_spam_signals(c.get("raw_text", "")):
            continue
        is_historical = False
        fs_raw = str(c.get("first_seen") or "").strip()
        if fs_raw:
            try:
                fs_dt = datetime.fromisoformat(fs_raw.replace("Z", "+00:00"))
                if fs_dt.tzinfo is None:
                    fs_dt = fs_dt.replace(tzinfo=timezone.utc)
                is_historical = (datetime.now(timezone.utc) - fs_dt).total_seconds() > 24 * 3600
            except Exception:
                pass
        now_s = now_ict_iso()
        new_links_payload[code] = {
            "url": c["url"],
            "link_type": c.get("link_type", "referral"),
            "trust_tier": "TIER3_PUBLIC",
            "sender": c["sender"],
            "source_platform": c["platform"],
            "source_url": c["source_url"],
            "status": "EXHAUSTED" if is_historical else "UNVERIFIED_NEEDS_FREE_LOGIN",
            "first_seen": fs_raw or now_s,
            "caught_at": now_s,
            "last_checked": now_s if is_historical else None,
            "alert_suppressed": True if is_historical else False,
            "notes": "STALE_HISTORICAL_OVER_24H" if is_historical else "Discovered by Guest Pass Deep Worker v3.5",
        }

    # Smart DM-Lead Scoring + Notification
    vetted_leads: list[dict[str, Any]] = []
    for lead in offer_leads:
        u = lead.get("url") or ""
        if not u or u in existing_dm_urls or u in scored_dm_urls:
            continue
        scored_dm_urls.add(u)
        score, summary = score_dm_lead_with_gemini(http, gemini_key, lead)
        if score >= 8:
            vetted_leads.append({**lead, "score": score, "vi_summary": summary})

    sync_res: dict[str, Any] = {}
    if (new_links_payload or vetted_leads) and not dry_run:
        s_code, s_txt, _ = http.request(
            "POST",
            f"{cloud_url}/api/sync",
            headers=auth_headers,
            json_body={
                "links": new_links_payload,
                "dm_leads": vetted_leads,
                "alert_new": True,
                "source_tag": "GitHub Actions Deep Radar" if os.environ.get("GITHUB_ACTIONS") == "true" else "Colab AI Ultra Deep Worker",
            },
            timeout=15.0,
        )
        if s_code == 200 and s_txt:
            sync_res = json.loads(s_txt)

        for vl in vetted_leads:
            dedup_key = "dmlead:" + hashlib.sha256(vl["url"].encode("utf-8")).hexdigest()[:16]
            msg_html = "\n".join([
                "💬 <b>KÈO DM TIỀM NĂNG MỚI (CLOUD DEEP RADAR)</b>",
                f"• <b>Điểm tin cậy:</b> <code>{vl['score']}/10</code>",
                f"• <b>Tác giả:</b> <code>{html_lib.escape(str(vl.get('author','')))}</code> ({html_lib.escape(str(vl.get('platform','')))})",
                f"• <b>Tóm tắt:</b> {html_lib.escape(str(vl.get('vi_summary','')))}",
                f"• <b>Bài gốc:</b> {html_lib.escape(str(vl.get('url','')))}",
                f"⏰ <code>{now_ict_clock()} ICT</code>",
            ])
            http.request(
                "POST",
                f"{cloud_url}/api/notify",
                headers=auth_headers,
                json_body={"html": msg_html, "dedup_key": dedup_key},
                timeout=8.0,
            )

    # Mirror backups/cache atomically
    if cache_dir and not dry_run:
        if not no_ledger_backup:
            ledger_bak_path = cache_dir / "ledger_backup.json"
            if new_links_payload or not ledger_bak_path.exists():
                merged_links = sync_res.get("links") or known_links
                atomic_write_json(
                    ledger_bak_path,
                    {"updated_at": now_ict_iso(), "total": len(merged_links), "links": merged_links},
                )
        if vetted_leads:
            scored_path = cache_dir / "dm_leads_scored.json"
            existing_scored = load_json_safe(scored_path, [])
            merged_scored = (vetted_leads + existing_scored)[:100]
            atomic_write_json(scored_path, merged_scored)
        if x_state_dirty and x_state_path:
            atomic_write_json(x_state_path, x_state)
        if tco_dirty:
            tco_keys = list(tco_cache.keys())
            if len(tco_keys) > 1500:
                for dk in tco_keys[:-1000]:
                    tco_cache.pop(dk, None)
            atomic_write_json(cache_dir / "tco_cache.json", tco_cache)

    return {
        "checked_at": now_ict_iso(),
        "cloud_known_codes": len(known_links),
        "candidates_scanned": len(candidates),
        "new_codes_found": len(new_links_payload),
        "new_codes": list(new_links_payload.keys()),
        "vetted_dm_leads": len(vetted_leads),
        "tco_cache_size": len(tco_cache),
        "dry_run": dry_run,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Claude Duet Cloud Deep Worker (Colab & GitHub Actions)")
    parser.add_argument("--once", action="store_true", help="Run a single sweep and exit")
    parser.add_argument("--dry-run", action="store_true", help="Read-only smoke test; do not push writes")
    parser.add_argument("--interval", type=int, default=60, help="Sweep interval in seconds (default 60)")
    parser.add_argument("--max-hours", type=float, default=23.8, help="Max session hours before clean exit")
    parser.add_argument("--drive-dir", type=str, default="", help="Backup/cache directory path")
    parser.add_argument("--cache-dir", type=str, default="", help="Alias for --drive-dir")
    parser.add_argument(
        "--no-ledger-backup",
        action="store_true",
        help="Do not write full ledger_backup.json into cache dir (recommended for GitHub Actions)",
    )
    args = parser.parse_args()

    cloud_url = get_secret("CLOUD_RADAR_URL", "").rstrip("/")
    sync_secret = get_secret("SYNC_API_SECRET", "")
    gemini_key = get_secret("GEMINI_API_KEY", "")
    if not cloud_url or not sync_secret:
        print("ERROR: Missing CLOUD_RADAR_URL or SYNC_API_SECRET.", file=sys.stderr)
        return 2

    dir_arg = args.cache_dir or args.drive_dir
    cache_dir = Path(dir_arg).expanduser() if dir_arg else None
    tco_cache: dict[str, str] = load_json_safe(cache_dir / "tco_cache.json", {}) if cache_dir else {}
    scored_dm_urls: set[str] = set()
    if cache_dir:
        for item in load_json_safe(cache_dir / "dm_leads_scored.json", []):
            if isinstance(item, dict) and item.get("url"):
                scored_dm_urls.add(item["url"])

    http = HttpClient()
    start_ts = time.time()
    max_sec = max(60.0, args.max_hours * 3600.0)
    handoff_threshold_sec = min(23.0 * 3600.0, max_sec * 0.96) if args.max_hours >= 2.0 else max_sec
    handoff_sent = False
    sweep_num = 0

    display_url = "<SECRET_CLOUD_RADAR>" if os.environ.get("GITHUB_ACTIONS") == "true" else cloud_url
    print(
        f"[{now_ict_clock()} ICT] Cloud Deep Worker started | url={display_url} | "
        f"gemini={'ON' if gemini_key else 'OFF'} | interval={args.interval}s | dry_run={args.dry_run}",
        flush=True,
    )

    while True:
        sweep_num += 1
        try:
            res = run_once(
                http=http,
                cloud_url=cloud_url,
                sync_secret=sync_secret,
                gemini_key=gemini_key,
                cache_dir=cache_dir,
                tco_cache=tco_cache,
                scored_dm_urls=scored_dm_urls,
                dry_run=args.dry_run,
                no_ledger_backup=args.no_ledger_backup,
            )
            print(
                f"[{now_ict_clock()} ICT] Sweep #{sweep_num}: known={res['cloud_known_codes']} | "
                f"scanned={res['candidates_scanned']} | +{res['new_codes_found']} new | "
                f"+{res['vetted_dm_leads']} DM leads | tco_cache={res['tco_cache_size']}",
                flush=True,
            )
        except Exception as exc:
            print(f"[{now_ict_clock()} ICT] Sweep #{sweep_num} WARN: {exc}", flush=True)

        if args.once:
            break

        elapsed = time.time() - start_ts
        if not handoff_sent and elapsed >= handoff_threshold_sec and not args.dry_run:
            handoff_sent = True
            hour_tag = datetime.now(ICT_TZ).strftime("%Y%m%d_%H")
            msg = "\n".join([
                "⏰ <b>NHẮC NHỞ COLAB SẮP HẾT PHIÊN 24 GIỜ</b>",
                "• Phiên Google Colab đã chạy ~23 giờ và sẽ tự nghỉ sạch để tránh ngắt đột ngột.",
                "• <b>Yên tâm:</b> Hệ thống <b>Cloudflare Worker 24/7</b> & <b>GitHub Actions</b> vẫn đang gác cổng liên tục không gián đoạn!",
                "• Khi rảnh Thầy mở lại Colab bấm <code>Ctrl+F9 (Run all)</code> để nối ca mới.",
            ])
            http.request(
                "POST",
                f"{cloud_url}/api/notify",
                headers={"Authorization": f"Bearer {sync_secret}"},
                json_body={"html": msg, "dedup_key": f"colab_23h_{hour_tag}"},
                timeout=8.0,
            )

        if elapsed >= max_sec:
            print(f"[{now_ict_clock()} ICT] Reached max_hours={args.max_hours}. Clean exit.", flush=True)
            break

        time.sleep(max(15, args.interval))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
