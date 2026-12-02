#!/usr/bin/env python3
"""
Claude Duet 24/7 Deep Worker (Google Colab AI Ultra & GitHub Actions)
- Zero-login, ban-safe parallel HTTP sweeping across ArcticShift Reddit (6 subs + megathreads),
  Yahoo! Japan Realtime X/Twitter (all 8 queries + deep t.co unshortening),
  Telegram Web (t.me/s), Skool, dev-null.sh, and HN Algolia.
- Optional Gemini API smart DM-lead scoring (genuine fresh offer vs beggar/expired).
- Atomic Google Drive / Actions cache backup + 23h Colab handoff via Cloud Radar /api/notify.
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

INVITE_RE = re.compile(
    r"(?:https?://)?claude\.ai/duet-invite/([A-Za-z0-9_-]{10})(?:\?([A-Za-z0-9_=&-]+))?",
    re.IGNORECASE,
)
TCO_RE = re.compile(r"https://t\.co/[A-Za-z0-9]+")
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>([\s\S]*?)</script>')

REJECT_OFFER_RE = re.compile(
    r"\b(anyone\s+(have|got|sitting)|does\s+anyone|can\s+i\s+get|could\s+anyone|"
    r"looking\s+for|need\s+an?\s+invite|pls|please\s+send|spare\s+an?\s+(invite|guest)|"
    r"dm\s+me\s+an?\s+invite|how\s+to\s+(share|send)|all\s+gone|stop\s+messaging)\b",
    re.IGNORECASE,
)
GENUINE_OFFER_RE = re.compile(
    r"\b((i\s+(have|got|still\s+have)|i've\s+got|giving\s+away|happy\s+to\s+share)\s+"
    r"([1-3]|three|two|a\s+couple|a\s+few|some|spare)?\s*(free\s+)?(claude\s+duet\s+)?(duet\s+)?invites?|"
    r"(have|got)\s+[1-3]\s+(claude\s+)?(duet\s+)?invites?\s+(left|to\s+share|available|for\s+us))\b",
    re.IGNORECASE,
)

DEFAULT_WATCHLIST = {
    "subreddits": ["ClaudeDuet", "Anthropic", "claude", "ClaudeAI", "ChatGPT", "singularity"],
    "active_megathreads": [
        {
            "id": "1y8nkdk",
            "url": "https://www.reddit.com/r/ClaudeDuet/comments/1y8nkdk/weekly_claude_duet_invite_thread_2/",
        },
        {
            "id": "1xwgjez",
            "url": "https://www.reddit.com/r/ClaudeDuet/comments/1xwgjez/weekly_claude_duet_invite_code_thread/",
        },
        {
            "id": "1y6lx6k",
            "url": "https://www.reddit.com/r/ClaudeDuet/comments/1y6lx6k/",
        },
    ],
    "yahoo_realtime_queries": [
        "Claude Duet 招待",
        '"Claude Duet" invite',
    ],
    "skool_urls": [
        "https://www.skool.com/invisible-links-and-workflows",
        "https://www.skool.com/chinese-maxxing-3324",
        "https://www.skool.com/chinese-maxxing-3324/claude-duet",
        "https://www.skool.com/invisible-links-and-workflows/free-7-day-trial-of-limited-access-claude-duet?p=d01659da",
    ],
    "telegram_web_channels": [
        "https://t.me/s/Kiber_potok",
        "https://t.me/s/linuxdo_tg",
        "https://t.me/s/durovs_code",
        "https://t.me/s/ClaudeDuet",
        "https://t.me/s/claudecode_news",
    ],
    "dev_null_urls": ["https://dev-null.sh"],
}

DEFAULT_REDDIT_UA = "web:duet-radar-deep:v2.0 (by /u/duet_radar_bot)"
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


def is_valid_duet_code(code: str) -> bool:
    if not code or not re.fullmatch(r"[A-Za-z0-9_-]{10}", code):
        return False
    if code[9] not in ("A", "Q", "g", "w"):
        return False
    try:
        raw = base64.urlsafe_b64decode(code + "==")
        return len(raw) == 7
    except Exception:
        return False


def extract_direct_invite_urls(text: str) -> list[dict[str, str]]:
    if not text:
        return []
    cleaned = (
        text.replace("&amp;", "&")
        .replace("\\/", "/")
        .replace("%2F", "/")
        .replace("%2f", "/")
        .replace("%3F", "?")
        .replace("%3f", "?")
        .replace("%3D", "=")
        .replace("%3d", "=")
    )
    out = []
    for m in INVITE_RE.finditer(cleaned):
        code = m.group(1)
        if not is_valid_duet_code(code):
            continue
        qs = f"?{m.group(2)}" if m.group(2) else ""
        out.append({"code": code, "url": f"https://claude.ai/duet-invite/{code}{qs}"})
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


def is_genuine_offer_without_link(text: str) -> bool:
    if not text or len(text) > 1200:
        return False
    if re.search(r"duet-invite/[A-Za-z0-9_-]{10}", text, re.IGNORECASE):
        return False
    low = text.lower()
    if "duet" not in low and "claude" not in low:
        return False
    if REJECT_OFFER_RE.search(text):
        return False
    return bool(GENUINE_OFFER_RE.search(text))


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
        "Claude Duet invite codes (score 8-10), vs someone begging/asking for an invite, "
        "spam, or saying invites are already gone (score 1-4).\n"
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

    # Prepare all zero-login HTTP fetch tasks cleanly
    subs = wl.get("subreddits") or DEFAULT_WATCHLIST["subreddits"]
    megathreads = (wl.get("active_megathreads") or DEFAULT_WATCHLIST["active_megathreads"])[:4]
    yahoo_queries = wl.get("yahoo_realtime_queries") or DEFAULT_WATCHLIST["yahoo_realtime_queries"]
    direct_pages = (
        [("Telegram Web", u) for u in (wl.get("telegram_web_channels") or DEFAULT_WATCHLIST["telegram_web_channels"])]
        + [("Skool", u) for u in (wl.get("skool_urls") or DEFAULT_WATCHLIST["skool_urls"])]
        + [("dev-null.sh", u) for u in (wl.get("dev_null_urls") or DEFAULT_WATCHLIST["dev_null_urls"])]
    )

    reddit_cid = get_secret("REDDIT_CLIENT_ID")
    reddit_csec = get_secret("REDDIT_CLIENT_SECRET")
    reddit_ua = get_secret("REDDIT_USER_AGENT", DEFAULT_REDDIT_UA) or DEFAULT_REDDIT_UA
    reddit_token = (
        get_reddit_access_token(http, reddit_cid, reddit_csec, reddit_ua)
        if reddit_cid and reddit_csec
        else ""
    )

    tasks: list[tuple[str, str, Any]] = []
    if reddit_token:
        oauth_hdrs = {"Authorization": f"bearer {reddit_token}", "User-Agent": reddit_ua}
        for ro_url in (
            "https://oauth.reddit.com/r/ClaudeDuet/comments?limit=30&raw_json=1",
            "https://oauth.reddit.com/r/ClaudeDuet/new?limit=15&raw_json=1",
            "https://oauth.reddit.com/search?q=%22duet-invite%22&sort=new&t=day&limit=25&raw_json=1",
        ):
            tasks.append(("reddit_oauth", ro_url, {"headers": oauth_hdrs}))

    for sub in subs:
        for kind, limit in (("comments", 40), ("posts", 20)):
            u = (
                f"https://arctic-shift.photon-reddit.com/api/{kind}/search"
                f"?subreddit={urllib.parse.quote(sub)}&limit={limit}&sort=desc"
            )
            tasks.append(("arctic_sub", u, {"sub": sub, "kind": kind}))
    for mt in megathreads:
        mt_id = mt.get("id")
        if not mt_id:
            continue
        u = (
            "https://arctic-shift.photon-reddit.com/api/comments/search"
            f"?link_id={urllib.parse.quote(mt_id)}&limit=60&sort=desc"
        )
        tasks.append(("arctic_mt", u, {"mt_id": mt_id, "mt_url": mt.get("url", "")}))
    for q in yahoo_queries:
        u = f"https://search.yahoo.co.jp/realtime/search?p={urllib.parse.quote(q)}&ei=UTF-8"
        tasks.append(("yahoo", u, {"query": q}))
    for plat, page_url in direct_pages:
        tasks.append(("direct", page_url, {"platform": plat, "page_url": page_url}))
    for hn_u in (
        "https://hn.algolia.com/api/v1/search_by_date?query=%22duet-invite%22&hitsPerPage=10",
        "https://hn.algolia.com/api/v1/search_by_date?query=%22Claude%20Duet%22%20invite&hitsPerPage=10",
    ):
        tasks.append(("hn", hn_u, {}))
    tasks.append(
        (
            "github_issues",
            "https://api.github.com/search/issues?q=%22duet-invite%22&sort=created&order=desc&per_page=10",
            {"headers": {"User-Agent": "duet-radar-deep/2.0", "Accept": "application/vnd.github+json"}},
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

        if kind_tag == "reddit_oauth":
            try:
                children = (json.loads(txt).get("data") or {}).get("children") or []
            except Exception:
                continue
            for child in children:
                d = (child or {}).get("data") or {}
                sub = str(d.get("subreddit") or "ClaudeDuet")
                author = str(d.get("author") or "unknown")
                permalink = (
                    f"https://www.reddit.com{d['permalink']}"
                    if d.get("permalink")
                    else f"https://www.reddit.com/r/{sub}/"
                )
                cu = d.get("created_utc")
                created_iso = datetime.fromtimestamp(cu, tz=timezone.utc).isoformat() if cu else now_ict_iso()
                body = d["body"] if "body" in d and d["body"] is not None else f"{d.get('title','')}\n{d.get('selftext','')}"
                for hit in extract_direct_invite_urls(body):
                    candidates.append({
                        **hit,
                        "sender": f"u/{author}",
                        "platform": f"Reddit OAuth r/{sub}",
                        "source_url": permalink,
                        "first_seen": created_iso,
                    })
                age_hours = (now_ms - cu * 1000.0) / 3600000.0 if cu else 99.0
                if age_hours <= 3.0 and is_genuine_offer_without_link(body):
                    offer_leads.append({
                        "platform": f"Reddit OAuth r/{sub}",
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
                            or re.search(r"duet-invite|claude\.ai|bit\.ly|tinyurl|t\.co", expanded, re.IGNORECASE)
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
                    src = str(item.get("html_url") or "https://github.com/search?q=duet-invite")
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

    # Deduplicate NEW codes & push to Cloudflare /api/sync with alert_new=True
    new_links_payload: dict[str, Any] = {}
    for c in candidates:
        code = c["code"]
        if code in known_links or code in new_links_payload:
            continue
        new_links_payload[code] = {
            "url": c["url"],
            "sender": c["sender"],
            "source_platform": c["platform"],
            "source_url": c["source_url"],
            "status": "UNVERIFIED_NEEDS_FREE_LOGIN",
            "first_seen": c["first_seen"],
            "caught_at": now_ict_iso(),
            "last_checked": None,
            "notes": "Discovered by Deep Cloud Worker",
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
