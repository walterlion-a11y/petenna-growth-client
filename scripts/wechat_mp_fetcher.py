"""WeChat Official Account (MP) name-based benchmark article fetcher.

Reuses the user's already logged-in mp.weixin.qq.com browser profile
(`data/browser_profiles/<project_id>/wechat`) in read-only mode to search
target official accounts by name (`cgi-bin/searchbiz`, cached locally by fakeid)
and fetch their latest and historical articles (`cgi-bin/appmsg` with count<=5).

STRICT SAFETY INVARIANTS:
- DRAFT_ONLY = True (strictly read-only; never publishes or mutates MP backend).
- Playwright is lazily imported so all pure parsing helpers & offline tests run
  on pure Python 3 stdlib with zero network calls.
- Built-in rate-limit protection: count<=5 pagination (max 3 pages = 15 items),
  same-origin browser fetch with X-Requested-With: XMLHttpRequest, local fakeid
  cache under gitignored data/, 4.0-6.5s random delay between requests, and
  immediate stop on ret == 200013 (rate limit) or ret == 200003 (session expired).
"""

from __future__ import annotations

import datetime as dt
import html
import json
import random
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any


DRAFT_ONLY = True

UTC_PLUS_8 = dt.timezone(dt.timedelta(hours=8))
MP_HOME_URL = "https://mp.weixin.qq.com/"
MP_SEARCHBIZ_URL = "https://mp.weixin.qq.com/cgi-bin/searchbiz"
MP_APPMSGPUBLISH_URL = "https://mp.weixin.qq.com/cgi-bin/appmsgpublish"
MP_APPMSG_URL = "https://mp.weixin.qq.com/cgi-bin/appmsg"
WECHAT_APPMSG_PAGE_SIZE = 5
WECHAT_APPMSG_MAX_PAGES = 3


def extract_mp_token(url: str) -> str:
    """Extract numeric/string `token` query parameter from an mp.weixin.qq.com URL."""
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    values = params.get("token") or []
    return values[0].strip() if values else ""


def build_appmsg_page_plan(
    max_per_account: int,
    page_size: int = WECHAT_APPMSG_PAGE_SIZE,
) -> list[tuple[int, int]]:
    """Split desired article count into WeChat-safe (begin, count) pages (count<=5, max 3 pages)."""
    safe_page_size = max(1, min(WECHAT_APPMSG_PAGE_SIZE, int(page_size)))
    target = max(0, int(max_per_account))
    if target == 0:
        return []
    capped = min(target, safe_page_size * WECHAT_APPMSG_MAX_PAGES)
    plan: list[tuple[int, int]] = []
    begin = 0
    remaining = capped
    while remaining > 0 and len(plan) < WECHAT_APPMSG_MAX_PAGES:
        count = min(safe_page_size, remaining)
        plan.append((begin, count))
        begin += count
        remaining -= count
    return plan


def load_fakeid_cache(cache_path: Path | str) -> dict[str, dict[str, str]]:
    """Load local fakeid cache JSON; return empty dict on missing or corrupt file."""
    path = Path(cache_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, dict) and v.get("fakeid"):
            cleaned[k] = {
                "nickname": str(v.get("nickname") or k),
                "fakeid": str(v["fakeid"]),
                "alias": str(v.get("alias") or ""),
                "round_head_img": str(v.get("round_head_img") or ""),
            }
    return cleaned


def save_fakeid_cache(cache_path: Path | str, cache: dict[str, dict[str, str]]) -> None:
    """Persist local fakeid cache JSON under gitignored data/ directory."""
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def parse_searchbiz_response(payload: dict[str, Any], target_name: str) -> dict[str, str] | None:
    """Parse cgi-bin/searchbiz JSON response; prefer exact nickname match, fallback to first."""
    if not isinstance(payload, dict):
        return None
    items = payload.get("list")
    if not isinstance(items, list) or not items:
        return None

    target_norm = (target_name or "").strip().lower()
    chosen: dict[str, Any] | None = None
    for entry in items:
        if not isinstance(entry, dict):
            continue
        nick = str(entry.get("nickname") or "").strip().lower()
        if target_norm and nick == target_norm:
            chosen = entry
            break

    if chosen is None:
        chosen = next((e for e in items if isinstance(e, dict)), None)
    if chosen is None:
        return None

    fakeid = str(chosen.get("fakeid") or "").strip()
    if not fakeid:
        return None
    return {
        "nickname": str(chosen.get("nickname") or "").strip(),
        "fakeid": fakeid,
        "alias": str(chosen.get("alias") or "").strip(),
        "round_head_img": str(chosen.get("round_head_img") or "").strip(),
    }


def _unix_to_cst_date(ts: Any) -> str:
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    return dt.datetime.fromtimestamp(val, tz=UTC_PLUS_8).strftime("%Y-%m-%d")


def _extract_publish_page(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Safely decode payload['publish_page'] (JSON string or dict) into a dict."""
    if not isinstance(payload, dict):
        return None
    raw_page = payload.get("publish_page")
    if isinstance(raw_page, dict):
        return raw_page
    if isinstance(raw_page, str) and raw_page.strip():
        try:
            decoded = json.loads(raw_page)
        except ValueError:
            return None
        if isinstance(decoded, dict):
            return decoded
    return None


def parse_appmsgpublish_response(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Parse cgi-bin/appmsgpublish nested JSON response into standard benchmark items."""
    publish_page = _extract_publish_page(payload)
    if publish_page is None:
        return []
    publish_list = publish_page.get("publish_list")
    if not isinstance(publish_list, list):
        return []

    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()

    for entry in publish_list:
        if not isinstance(entry, dict):
            continue
        raw_info = entry.get("publish_info")
        if isinstance(raw_info, str) and raw_info.strip():
            try:
                publish_info = json.loads(raw_info)
            except ValueError:
                continue
        elif isinstance(raw_info, dict):
            publish_info = raw_info
        else:
            continue
        if not isinstance(publish_info, dict):
            continue

        sent_info = publish_info.get("sent_info")
        fallback_ts = sent_info.get("time") if isinstance(sent_info, dict) else 0

        appmsgex = publish_info.get("appmsgex")
        if not isinstance(appmsgex, list):
            continue

        for item in appmsgex:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            url = str(item.get("link") or item.get("url") or "").strip()
            if (url and url in seen_urls) or (title in seen_titles):
                continue
            ts = item.get("update_time") or item.get("create_time") or fallback_ts or 0
            published_date = _unix_to_cst_date(ts)
            results.append(
                {
                    "title": title,
                    "url": url,
                    "published_date": published_date,
                    "digest": str(item.get("digest") or "").strip(),
                    "cover": str(item.get("cover") or "").strip(),
                }
            )
            seen_titles.add(title)
            if url:
                seen_urls.add(url)

    return results


def parse_appmsg_list_response(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Parse cgi-bin/appmsg JSON response into standard benchmark items."""
    if not isinstance(payload, dict):
        return []
    raw_list = payload.get("app_msg_list")
    if not isinstance(raw_list, list):
        return []

    results: list[dict[str, str]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        url = str(item.get("link") or item.get("url") or "").strip()
        ts = item.get("update_time") or item.get("create_time") or 0
        published_date = _unix_to_cst_date(ts)
        results.append(
            {
                "title": title,
                "url": url,
                "published_date": published_date,
                "digest": str(item.get("digest") or "").strip(),
                "cover": str(item.get("cover") or "").strip(),
            }
        )
    return results


def extract_wechat_article_text(html_text: str, max_chars: int = 1200) -> str:
    """Extract clean plain text from WeChat article HTML (preferring id='js_content')."""
    if not html_text:
        return ""
    segment = html_text
    js_match = re.search(
        r'<div[^>]*id=["\']js_content["\'][^>]*>(.*?)</div>\s*(?:<script|<div[^>]*id=["\']js_tags|</section|</body>)',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if js_match:
        segment = js_match.group(1)
    else:
        js_start = re.search(
            r'<div[^>]*id=["\']js_content["\'][^>]*>(.*)',
            html_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if js_start:
            segment = js_start.group(1)

    cleaned = re.sub(
        r"<(script|style)[^>]*>.*?</\1>", " ", segment, flags=re.IGNORECASE | re.DOTALL
    )
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        return cleaned[:max_chars].rstrip()
    return cleaned


def _random_sleep(delay_range: tuple[float, float]) -> None:
    low, high = delay_range
    if high <= 0:
        return
    lo = max(0.0, float(low))
    hi = max(lo, float(high))
    time.sleep(random.uniform(lo, hi))


def _mp_get_json(page: Any, url: str, params: dict[str, Any]) -> dict[str, Any]:
    """Perform a same-origin GET JSON call inside the MP browser page context with XHR headers."""
    query_str = urllib.parse.urlencode(params)
    full_url = f"{url}?{query_str}" if query_str else url
    try:
        data = page.evaluate(
            """async (targetUrl) => {
                const resp = await fetch(targetUrl, {
                    method: 'GET',
                    credentials: 'include',
                    headers: {
                        'X-Requested-With': 'XMLHttpRequest',
                        'Accept': 'application/json, text/javascript, */*; q=0.01'
                    }
                });
                return await resp.json();
            }""",
            full_url,
        )
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    # Fallback: ctx.request.get with explicit same-origin Referer & XMLHttpRequest header
    resp = page.context.request.get(
        url,
        params=params,
        headers={
            "Referer": page.url or MP_HOME_URL,
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        },
        timeout=15000,
    )
    return resp.json()


def fetch_wechat_mp_articles_via_profile(
    account_names: list[str],
    profile_dir: Path | str,
    *,
    max_per_account: int = 10,
    delay_range: tuple[float, float] = (4.0, 6.5),
    headless: bool = True,
) -> dict[str, Any]:
    """Fetch articles for target WeChat Official Accounts by name using a logged-in MP profile."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    names = [str(n).strip() for n in account_names if str(n).strip()]
    if not names:
        return {
            "ok": True,
            "needs_login": False,
            "rate_limited": False,
            "error": "",
            "accounts": {},
        }

    prof_path = Path(profile_dir)
    if not prof_path.is_dir() or not any(prof_path.iterdir()):
        return {
            "ok": False,
            "needs_login": True,
            "rate_limited": False,
            "error": "微信公众号后台未登录或已过期，请先在平台列表点击扫码登录",
            "accounts": {},
        }

    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return {
            "ok": False,
            "needs_login": False,
            "rate_limited": False,
            "error": "未安装 Playwright，请先执行 py -3 -m pip install playwright",
            "accounts": {},
        }

    cache_path = prof_path.parent / "wechat_fakeid_cache.json"
    fakeid_cache = load_fakeid_cache(cache_path)
    cache_dirty = False

    page_plan = build_appmsg_page_plan(max_per_account, page_size=WECHAT_APPMSG_PAGE_SIZE)
    accounts_out: dict[str, list[dict[str, str]]] = {}
    needs_login = False
    rate_limited = False
    error_msg = ""

    with sync_playwright() as p:
        ctx = None
        try:
            try:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(prof_path.resolve()),
                    channel="msedge",
                    headless=headless,
                )
            except Exception:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(prof_path.resolve()),
                    headless=headless,
                )

            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(MP_HOME_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            token = extract_mp_token(page.url)
            if not token:
                return {
                    "ok": False,
                    "needs_login": True,
                    "rate_limited": False,
                    "error": "微信公众号后台未登录或已过期，请先在平台列表点击扫码登录",
                    "accounts": {},
                }

            for idx, name in enumerate(names):
                if idx > 0:
                    _random_sleep(delay_range)

                biz = fakeid_cache.get(name)
                if biz is None:
                    sb_json = _mp_get_json(
                        page,
                        MP_SEARCHBIZ_URL,
                        {
                            "action": "search_biz",
                            "begin": 0,
                            "count": 5,
                            "query": name,
                            "token": token,
                            "lang": "zh_CN",
                            "f": "json",
                            "ajax": 1,
                        },
                    )
                    ret = int((sb_json.get("base_resp") or {}).get("ret", 0))
                    if ret == 200013:
                        rate_limited = True
                        error_msg = "触发微信公众平台频率限制（200013），已立即停止并保留已拉取结果，请稍后再试"
                        break
                    if ret == 200003:
                        needs_login = True
                        error_msg = "微信公众号后台登录态已失效（200003），请先在平台列表重新扫码登录"
                        break

                    biz = parse_searchbiz_response(sb_json, name)
                    if not biz:
                        accounts_out[name] = []
                        continue
                    fakeid_cache[name] = biz
                    cache_dirty = True
                    _random_sleep(delay_range)

                collected: list[dict[str, str]] = []
                for page_idx, (begin, count) in enumerate(page_plan):
                    if page_idx > 0:
                        _random_sleep(delay_range)

                    pub_json = _mp_get_json(
                        page,
                        MP_APPMSGPUBLISH_URL,
                        {
                            "sub": "list",
                            "search_field": "null",
                            "begin": begin,
                            "count": count,
                            "query": "",
                            "fakeid": biz["fakeid"],
                            "type": "101_1",
                            "free_publish_type": 1,
                            "sub_action": "list_ex",
                            "token": token,
                            "lang": "zh_CN",
                            "f": "json",
                            "ajax": 1,
                        },
                    )
                    pub_ret = int((pub_json.get("base_resp") or {}).get("ret", 0))
                    if pub_ret == 200013:
                        rate_limited = True
                        error_msg = "触发微信公众平台频率限制（200013），已立即停止并保留已拉取结果，请稍后再试"
                        break
                    if pub_ret == 200003:
                        needs_login = True
                        error_msg = "微信公众号后台登录态已失效（200003），请先在平台列表重新扫码登录"
                        break

                    pub_page = _extract_publish_page(pub_json) if pub_ret == 0 else None
                    if pub_page is not None:
                        batch = parse_appmsgpublish_response(pub_json)
                        collected.extend(batch)
                        pub_list = pub_page.get("publish_list")
                        if not isinstance(pub_list, list) or len(pub_list) < count:
                            break
                        continue

                    # Fallback once to legacy cgi-bin/appmsg?action=list_ex
                    _random_sleep(delay_range)
                    msg_json = _mp_get_json(
                        page,
                        MP_APPMSG_URL,
                        {
                            "action": "list_ex",
                            "begin": begin,
                            "count": count,
                            "fakeid": biz["fakeid"],
                            "type": 9,
                            "query": "",
                            "token": token,
                            "lang": "zh_CN",
                            "f": "json",
                            "ajax": 1,
                        },
                    )
                    msg_ret = int((msg_json.get("base_resp") or {}).get("ret", 0))
                    if msg_ret == 200013:
                        rate_limited = True
                        error_msg = "触发微信公众平台频率限制（200013），已立即停止并保留已拉取结果，请稍后再试"
                        break
                    if msg_ret == 200003:
                        needs_login = True
                        error_msg = "微信公众号后台登录态已失效（200003），请先在平台列表重新扫码登录"
                        break

                    batch = parse_appmsg_list_response(msg_json)
                    collected.extend(batch)
                    if len(batch) < count:
                        break

                accounts_out[name] = collected
                if rate_limited or needs_login:
                    break
        except Exception as exc:
            error_msg = f"微信公众号后台拉取异常: {exc}"
        finally:
            if cache_dirty:
                try:
                    save_fakeid_cache(cache_path, fakeid_cache)
                except OSError:
                    pass
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass

    return {
        "ok": (not needs_login) and (not rate_limited) and (not error_msg),
        "needs_login": needs_login,
        "rate_limited": rate_limited,
        "error": error_msg,
        "accounts": accounts_out,
    }
