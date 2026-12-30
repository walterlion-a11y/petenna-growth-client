#!/usr/bin/env python3
"""Benchmark account fetcher with permanent deduplication and 10/day history hard cap.

Pure Python 3 stdlib (urllib.request + xml.etree.ElementTree + json).
Read-only public RSS/Atom/JSON feeds only; never scrapes authenticated endpoints.
STRICT SAFETY INVARIANT: DRAFT_ONLY = True.
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import html
import ipaddress
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from project_store import ProjectStore, make_source_fingerprint  # noqa: E402


DRAFT_ONLY = True


def is_wechat_mp_name_account(account: dict[str, Any]) -> bool:
    """Return True when account is a WeChat OA tracked by name (no http/https feed URL)."""
    platform = str(account.get("platform") or "").strip().lower()
    if platform != "wechat":
        return False
    raw_url = str(account.get("feed_url") or account.get("url") or "").strip().lower()
    return not (raw_url.startswith("http://") or raw_url.startswith("https://"))


def build_public_search_rss_url(account_name: str) -> str:
    """Build a zero-login Google News public RSS search URL for a benchmark account name."""
    cleaned = (account_name or "").strip()
    if not cleaned:
        return ""
    encoded = urllib.parse.quote(cleaned, safe="")
    return f"https://news.google.com/rss/search?q={encoded}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"


def is_safe_public_http_url(url: str) -> bool:
    """SSRF guard: allow only public http/https URLs; reject localhost/loopback/private/link-local."""
    cleaned = (url or "").strip()
    if not cleaned:
        return False
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Domain name: require at least one dot to reject bare intranet hostnames
        return "." in host

    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    ipv4_mapped = getattr(ip, "ipv4_mapped", None)
    if ipv4_mapped is not None and (
        ipv4_mapped.is_loopback
        or ipv4_mapped.is_private
        or ipv4_mapped.is_link_local
        or ipv4_mapped.is_multicast
        or ipv4_mapped.is_reserved
        or ipv4_mapped.is_unspecified
    ):
        return False
    return True


def parse_public_article_html(
    html_text: str,
    fallback_url: str = "",
    max_chars: int = 1200,
) -> dict[str, str]:
    """Extract clean title and excerpt from a public web page or WeChat article HTML."""
    raw_html = html_text or ""
    title = ""

    # 1. Prefer og:title
    for pat in (
        r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:title["\']',
    ):
        m = re.search(pat, raw_html, flags=re.IGNORECASE)
        if m and m.group(1).strip():
            title = m.group(1).strip()
            break

    # 2. WeChat msg_title fallback
    if not title:
        m = re.search(
            r'(?:var\s+)?msg_title\s*=\s*(?:htmlDecode\()?\s*["\']([^"\']+)["\']',
            raw_html,
            flags=re.IGNORECASE,
        )
        if m and m.group(1).strip():
            title = m.group(1).strip()

    # 3. Standard <title> tag fallback
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.IGNORECASE | re.DOTALL)
        if m and m.group(1).strip():
            title = m.group(1).strip()

    title = re.sub(r"\s+", " ", html.unescape(title)).strip() or fallback_url

    # Extract body segment: prefer WeChat #js_content, then <article>, then <body>
    segment = raw_html
    js_match = re.search(
        r'<div[^>]*id=["\']js_content["\'][^>]*>(.*?)</div>\s*(?:<script|<div[^>]*id=["\']js_tags|</section|</body>)',
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if js_match:
        segment = js_match.group(1)
    else:
        js_start = re.search(
            r'<div[^>]*id=["\']js_content["\'][^>]*>(.*)',
            raw_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if js_start:
            segment = js_start.group(1)
        else:
            art_match = re.search(
                r"<article[^>]*>(.*?)</article>",
                raw_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if art_match:
                segment = art_match.group(1)
            else:
                body_match = re.search(
                    r"<body[^>]*>(.*?)</body>",
                    raw_html,
                    flags=re.IGNORECASE | re.DOTALL,
                )
                if body_match:
                    segment = body_match.group(1)

    cleaned = re.sub(
        r"<(script|style|noscript)[^>]*>.*?</\1>",
        " ",
        segment,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()

    return {
        "url": fallback_url,
        "title": title,
        "excerpt": cleaned,
    }


def fetch_public_article_preview(article_url: str, timeout_s: int = 10) -> dict[str, str]:
    """Fetch a public http/https article URL (SSRF-guarded) and return title + excerpt."""
    url = (article_url or "").strip()
    if not is_safe_public_http_url(url):
        raise ValueError("仅允许公开的 http/https 文章链接，已拦截本机或内网地址")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    last_exc: Exception | None = None
    raw = b""
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read(2 * 1024 * 1024)
            last_exc = None
            break
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.4)
    if last_exc is not None:
        raise last_exc

    html_text = raw.decode("utf-8", errors="replace")
    return parse_public_article_html(html_text, fallback_url=url)


def _normalize_date_str(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
        return text[:10]
    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed is not None:
            return parsed.date().isoformat()
    except (TypeError, ValueError):
        pass
    return ""


def fetch_account_feed(
    feed_url: str,
    timeout_s: int = 8,
    retries: int = 2,
) -> list[dict[str, str]]:
    """Fetch public read-only RSS/Atom/JSON feed items. Gracefully returns [] on any error."""
    url = (feed_url or "").strip()
    if not url:
        return []
    headers = {"User-Agent": "social-growth-benchmark-fetcher/1.0 (+read-only)"}
    attempts = max(1, int(retries))
    raw: bytes | None = None
    for idx in range(attempts):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, OSError, ValueError):
            raw = None
            if idx + 1 < attempts:
                time.sleep(0.4)
    if raw is None:
        return []

    stripped = raw.lstrip()
    items: list[dict[str, str]] = []
    if stripped.startswith((b"{", b"[")):
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            return []
        records = (
            data
            if isinstance(data, list)
            else (data.get("data") or data.get("items") or data.get("list") or [])
            if isinstance(data, dict)
            else []
        )
        for rec in records:
            if not isinstance(rec, dict):
                continue
            title = str(rec.get("title") or rec.get("name") or "").strip()
            link = str(rec.get("url") or rec.get("link") or "").strip()
            pub = _normalize_date_str(
                str(rec.get("published_date") or rec.get("published") or rec.get("created_at") or "")
            )
            if title:
                items.append({"title": title, "url": link, "published_date": pub})
        return items

    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []

    for elem in root.findall(".//item"):
        title = (elem.findtext("title") or "").strip()
        link = (elem.findtext("link") or "").strip()
        pub = _normalize_date_str(elem.findtext("pubDate") or "")
        if title:
            items.append({"title": title, "url": link, "published_date": pub})
    if not items:
        for elem in root.iter():
            if elem.tag.endswith("entry"):
                title = ""
                link = ""
                pub = ""
                for child in elem:
                    if child.tag.endswith("title") and child.text:
                        title = child.text.strip()
                    elif child.tag.endswith("link"):
                        link = child.attrib.get("href", "") or (child.text or "").strip()
                    elif (child.tag.endswith("published") or child.tag.endswith("updated")) and child.text:
                        pub = pub or _normalize_date_str(child.text)
                if title:
                    items.append({"title": title, "url": link, "published_date": pub})
    return items


def ingest_benchmark_items(
    store: ProjectStore,
    project_id: str,
    account: dict[str, Any],
    raw_items: list[dict[str, Any]],
    *,
    today_str: str,
    daily_history_limit: int = 10,
) -> dict[str, Any]:
    """Ingest today's latest + up to `daily_history_limit` historical items with permanent dedup."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    account_id = str(account.get("id") or account.get("name") or "default").strip()
    platform = str(account.get("platform") or "xiaohongshu").strip().lower()
    cap = max(0, int(daily_history_limit))

    today_items: list[dict[str, Any]] = []
    history_items: list[dict[str, Any]] = []
    for item in raw_items:
        pub_date = str(item.get("published_date") or "").strip()
        if pub_date == today_str:
            today_items.append(item)
        else:
            history_items.append(item)

    ingested_today = 0
    ingested_history = 0
    skipped_duplicate = 0
    deferred_by_quota = 0

    # 1. Always ingest unseen "today's latest" items
    for item in today_items:
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title:
            continue
        fp = make_source_fingerprint(platform, account_id, url or title)
        if store.is_benchmark_seen(project_id, fp):
            skipped_duplicate += 1
            continue
        store.mark_benchmark_seen(
            project_id,
            account_id,
            fp,
            title=title,
            url=url,
            is_today=True,
            fetched_date=today_str,
        )
        store.create_draft_record(
            project_id,
            source_type="benchmark_today",
            source_ref=url or title,
            platform=platform,
            title=title,
            status="draft_generated",
        )
        ingested_today += 1

    # 2. Ingest unseen historical items up to the daily hard cap
    used_today_history = store.count_today_history_fetched(project_id, account_id, today_str)
    remaining_quota = max(0, cap - used_today_history)

    for item in history_items:
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title:
            continue
        fp = make_source_fingerprint(platform, account_id, url or title)
        if store.is_benchmark_seen(project_id, fp):
            skipped_duplicate += 1
            continue
        if remaining_quota <= 0:
            deferred_by_quota += 1
            continue
        store.mark_benchmark_seen(
            project_id,
            account_id,
            fp,
            title=title,
            url=url,
            is_today=False,
            fetched_date=today_str,
        )
        store.create_draft_record(
            project_id,
            source_type="benchmark_history",
            source_ref=url or title,
            platform=platform,
            title=title,
            status="draft_generated",
        )
        remaining_quota -= 1
        ingested_history += 1

    stats = store.get_benchmark_stats(
        project_id, account_id, today_str, daily_history_limit=cap
    )
    return {
        "project_id": project_id,
        "account_id": account_id,
        "platform": platform,
        "date": today_str,
        "ingested_today": ingested_today,
        "ingested_history": ingested_history,
        "total_ingested": ingested_today + ingested_history,
        "skipped_duplicate": skipped_duplicate,
        "deferred_by_quota": deferred_by_quota,
        "stats": stats,
    }


def _build_dry_run_items(account_id: str, today_str: str) -> list[dict[str, str]]:
    items = [
        {
            "title": f"[{account_id}] 今日爆款参考：下班桌面治愈改造",
            "url": f"https://example.invalid/{account_id}/today-1",
            "published_date": today_str,
        }
    ]
    for i in range(1, 13):
        items.append(
            {
                "title": f"[{account_id}] 历史爆款笔记 #{i:02d}",
                "url": f"https://example.invalid/{account_id}/hist-{i:02d}",
                "published_date": "2026-12-01",
            }
        )
    return items


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch benchmark accounts with 10/day history cap and permanent deduplication."
    )
    parser.add_argument("--db", default="data/social_growth.db", help="SQLite DB path")
    parser.add_argument("--project", default=None, help="Target project_id in store")
    parser.add_argument(
        "--project-file",
        default=None,
        help="Optional project JSON file to upsert into store before running",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Offline dry-run using mock benchmark items (no network requests)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    today_str = dt.date.today().isoformat()

    with ProjectStore(args.db) as store:
        project_id = args.project
        if args.project_file:
            project_data = json.loads(Path(args.project_file).read_text(encoding="utf-8"))
            saved = store.upsert_project(project_data)
            project_id = project_id or saved["project_id"]

        if not project_id:
            print("[SG-15] ERROR: 请指定 --project 或 --project-file", file=sys.stderr)
            return 2

        project = store.get_project(project_id)
        if not project:
            print(f"[SG-15] ERROR: 项目不存在: {project_id}", file=sys.stderr)
            return 1

        summaries: list[dict[str, Any]] = []
        for account in project.get("benchmark_accounts") or []:
            acc_id = str(account.get("id") or account.get("name") or "bench")
            limit = int(account.get("daily_history_limit", 10))
            if args.dry_run:
                raw_items = _build_dry_run_items(acc_id, today_str)
            else:
                raw_items = fetch_account_feed(str(account.get("feed_url") or account.get("url") or ""))
            res = ingest_benchmark_items(
                store,
                project_id,
                account,
                raw_items,
                today_str=today_str,
                daily_history_limit=limit,
            )
            summaries.append(res)

    print(
        json.dumps(
            {
                "mode": "dry-run" if args.dry_run else "fetch",
                "draft_only": DRAFT_ONLY,
                "project_id": project_id,
                "date": today_str,
                "accounts": summaries,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
