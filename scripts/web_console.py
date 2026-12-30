#!/usr/bin/env python3
"""Local Multi-Project Growth Web Console (http://127.0.0.1:8787).

Pure Python 3 stdlib (http.server.ThreadingHTTPServer + sqlite3 + urllib.parse).
- Loopback-only binding by default (127.0.0.1:8787).
- STRICT SAFETY INVARIANT: DRAFT_ONLY = True
DEFAULT_PETENNA_GATEWAY_URL = "https://www.petenna.com/sg-api"
DEFAULT_PETENNA_TOPUP_URL = "https://www.petenna.com/pay/?product=DIRECTOR_POINTS"
DEFAULT_PETENNA_ACCOUNT_URL = "https://www.petenna.com/account/" (only launches push_to_draft_box.py --keep-open).
- Strict path-traversal protection on /api/asset (only allows drafts/ and media/).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from benchmark_fetcher import (  # noqa: E402
    _build_dry_run_items,
    build_public_search_rss_url,
    fetch_account_feed,
    fetch_public_article_preview,
    ingest_benchmark_items,
    is_safe_public_http_url,
    is_wechat_mp_name_account,
)
from comment_assistant import (  # noqa: E402
    DOMESTIC_COMMENT_PLATFORMS,
    GLOBAL_COMMENT_PLATFORMS,
    run_comment_scan,
)
from wechat_mp_fetcher import fetch_wechat_mp_articles_via_profile  # noqa: E402
from generate_daily_drafts import (  # noqa: E402
    resolve_llm_credentials,
    run_pipeline as run_daily_pipeline,
)
from generate_weekly_topics import (  # noqa: E402
    DEFAULT_MOCK_HOT_TRENDS,
    fetch_public_hot_trends,
    run_weekly_planner,
)
from project_store import (  # noqa: E402
    DRAFT_STATUSES,
    EXTRA_DOMESTIC_PLATFORMS,
    GLOBAL_PLATFORMS,
    ProjectStore,
    find_similar_existing_title,
    get_project_profile_dir,
    normalize_browser_profile_spec,
)
from push_to_draft_box import SUPPORTED_PLATFORMS  # noqa: E402
from rewrite_engine import (  # noqa: E402
    ORIGINAL_INPUT_MODES,
    ORIGINAL_STYLE_PRESETS,
    distill_user_strategy_profile,
    generate_caption_bundle_for_user_media,
    generate_original_to_platforms,
    match_trending_hashtags,
    redact_benchmark_mentions,
    rewrite_article_to_four_platforms,
    run_original_interview_turn,
    synthesize_conversation_to_original_input,
)
from unified_browser import (  # noqa: E402
    DEFAULT_CDP_PORT,
    PLATFORM_TAB_URLS,
    ensure_account_browser,
    ensure_unified_browser,
    get_account_profile_dir,
    get_unified_profile_dir,
    probe_account_login_state,
    probe_unified_browser_login_states,
    resolve_account_cdp_port,
    resolve_account_cdp_url,
    resolve_project_cdp_port,
    resolve_project_cdp_url,
)
from verify_draft_boxes import run_draft_box_audit  # noqa: E402


DRAFT_ONLY = True
CLIENT_VERSION = "2.6.4"
DEFAULT_PETENNA_GATEWAY_URL = "https://www.petenna.com/sg-api"
DEFAULT_PETENNA_TOPUP_URL = "https://www.petenna.com/pay/?product=DIRECTOR_POINTS"
DEFAULT_PETENNA_ACCOUNT_URL = "https://www.petenna.com/account/"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
ALLOWED_ASSET_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".html", ".svg"}
MAX_UPLOAD_BODY_BYTES = 300 * 1024 * 1024
ALLOWED_IMAGE_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_VIDEO_UPLOAD_EXTS = {".mp4", ".mov"}
_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DEFAULT_DURATION_DISCOUNTS: dict[str, float] = {
    "1": 1.0,
    "3": 0.95,
    "6": 0.90,
    "12": 0.85,
}


def compute_discounted_plan_points(
    monthly_points: int,
    months: int,
    duration_discounts: dict[str, float] | None = None,
) -> dict[str, int | float]:
    """Compute original/final/saved points and discount rate for a monthly plan duration."""
    m = max(1, int(months))
    unit = max(0, int(monthly_points))
    orig = unit * m
    disc_map = duration_discounts if isinstance(duration_discounts, dict) else DEFAULT_DURATION_DISCOUNTS
    raw_rate = disc_map.get(str(m))
    if raw_rate is None and m in disc_map:  # type: ignore[operator]
        raw_rate = disc_map[m]  # type: ignore[index]
    if raw_rate is None:
        raw_rate = DEFAULT_DURATION_DISCOUNTS.get(str(m), 1.0)
    try:
        rate = float(raw_rate)
    except (TypeError, ValueError):
        rate = 1.0
    if rate <= 0.0 or rate > 1.0:
        rate = 1.0
    final = max(1, int(round(orig * rate))) if orig > 0 else 0
    return {
        "original_points": orig,
        "final_points": final,
        "saved_points": max(0, orig - final),
        "discount_rate": rate,
    }


def mask_secret_token(token: str) -> str:
    """Return masked summary of a secret token (e.g. sk-****abcd); never exposes plaintext."""
    s = str(token or "").strip()
    if not s or s.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")):
        return ""
    if len(s) <= 6:
        return f"****{s[-2:]}" if len(s) >= 2 else "****"
    if s.startswith("sk-"):
        return f"sk-****{s[-4:]}"
    return f"{s[:3]}****{s[-4:]}"


def _mask_webhook_url(url: str) -> str:
    """Return masked summary of a WeCom webhook URL without exposing plaintext key."""
    s = str(url or "").strip()
    if not s or "REPLACE_WITH" in s or s.startswith(("REPLACE_", "CHANGE_")):
        return ""
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    qs = urllib.parse.parse_qs(parsed.query)
    key_vals = qs.get("key") or []
    key_str = str(key_vals[0] if key_vals else "").strip()
    if key_str:
        tail = key_str[-4:] if len(key_str) >= 4 else key_str[-2:]
        return f"{parsed.netloc}/...key=****{tail}"
    tail = s[-4:] if len(s) >= 4 else s[-2:]
    return f"{parsed.netloc}/...****{tail}"


def _has_effective_llm_key() -> bool:
    api_key, _, _ = resolve_llm_credentials()
    return bool(api_key)


def _open_path_in_file_manager(target_path: Path | str, *, select_file: Path | str | None = None) -> bool:
    """Open a local directory or highlight a file in Windows Explorer / macOS Finder / Linux file manager."""
    sel = Path(select_file) if select_file else None
    tdir = Path(target_path) if target_path else None
    try:
        if sys.platform.startswith("win"):
            if sel and sel.is_file():
                subprocess.Popen(["explorer.exe", f"/select,{sel}"])
                return True
            if tdir and tdir.is_dir():
                subprocess.Popen(["explorer.exe", str(tdir)])
                return True
        elif sys.platform == "darwin":
            if sel and sel.is_file():
                subprocess.Popen(["open", "-R", str(sel)])
                return True
            if tdir and tdir.is_dir():
                subprocess.Popen(["open", str(tdir)])
                return True
        else:
            opener = shutil.which("xdg-open")
            if opener:
                target = sel.parent if (sel and sel.is_file()) else tdir
                if target and target.is_dir():
                    subprocess.Popen([opener, str(target)])
                    return True
    except OSError:
        return False
    return False


def _read_env_file_map(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.is_file():
        return out
    try:
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip()
    except OSError:
        return out
    return out


def _upsert_env_vars(env_path: Path, updates: dict[str, str]) -> None:
    """Safely upsert KEY=VALUE pairs into a local .env file without clobbering unrelated entries."""
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                new_lines.append(f"{k}={remaining.pop(k)}")
                continue
        new_lines.append(line)
    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _format_balance_display(remaining: float, currency: str) -> str:
    cur = (currency or "¥").strip() or "¥"
    if cur in ("¥", "$", "￥", "€"):
        return f"{cur}{remaining:.2f}"
    return f"{remaining:.2f} {cur}"


def _parse_optional_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _format_plan_balance_display(
    plan_name: str,
    remaining: float,
    currency: str,
    img_used: int | None,
    img_quota: int | None,
) -> str:
    clean_plan = (plan_name or "").strip()
    if clean_plan and img_quota is not None:
        pts_str = (
            str(int(round(remaining)))
            if abs(remaining - round(remaining)) < 1e-6
            else f"{remaining:.2f}"
        )
        return f"👑 {clean_plan} · 配图 {int(img_used or 0)}/{int(img_quota)} · 积分 {pts_str}"
    if clean_plan:
        return f"👑 {clean_plan} · {_format_balance_display(remaining, currency)}"
    return _format_balance_display(remaining, currency)


def fetch_gateway_balance(
    gateway_url: str,
    token: str,
    *,
    timeout: float = 5.0,
    opener: Any = None,
) -> dict[str, Any]:
    """Query unified gateway balance supporting custom /api/v1/balance (with optional monthly plan) and One API billing."""
    empty_plan: dict[str, Any] = {
        "username": "",
        "mobile_masked": "",
        "plan": "",
        "plan_name": "",
        "expires_at": "",
        "max_account_slots": None,
        "allow_global_platforms": False,
        "monthly_chat_quota": None,
        "monthly_chat_used": None,
        "monthly_image_quota": None,
        "monthly_image_used": None,
    }
    raw_url = str(gateway_url or "").strip().rstrip("/")
    clean_tok = str(token or "").strip()
    if not raw_url.lower().startswith(("http://", "https://")) or not clean_tok:
        return {
            "ok": False,
            "remaining": None,
            "currency": "¥",
            "balance_display": "",
            "low_balance": False,
            "topup_url": "",
            "source": "",
            "error": "未配置有效的网关地址或授权码",
            **empty_plan,
        }

    root_base = raw_url[:-3] if raw_url.lower().endswith("/v1") else raw_url
    v1_base = raw_url if raw_url.lower().endswith("/v1") else f"{raw_url}/v1"
    open_fn = opener or urllib.request.urlopen
    headers = {
        "Authorization": f"Bearer {clean_tok}",
        "Accept": "application/json",
    }

    def _get_json(url: str) -> dict[str, Any]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("Gateway balance response is not a JSON object")
        return parsed

    last_error = ""

    # Protocol A: Custom portal minimal endpoint GET {root}/api/v1/balance
    try:
        data_a = _get_json(f"{root_base}/api/v1/balance")
        val_raw = None
        for key in ("balance", "remaining", "quota"):
            if key in data_a and data_a[key] is not None and not isinstance(data_a[key], bool):
                val_raw = data_a[key]
                break
        plan = str(data_a.get("plan") or "").strip()
        plan_name = str(data_a.get("plan_name") or "").strip()
        if val_raw is not None or plan_name:
            remaining = max(0.0, float(val_raw)) if val_raw is not None else 0.0
            currency = str(data_a.get("currency") or "¥").strip() or "¥"
            topup = str(data_a.get("topup_url") or "").strip()
            expires_at = str(data_a.get("expires_at") or "").strip()
            max_account_slots = _parse_optional_int(data_a.get("max_account_slots"))
            allow_global_platforms = bool(data_a.get("allow_global_platforms", False))
            monthly_chat_quota = _parse_optional_int(data_a.get("monthly_chat_quota"))
            monthly_chat_used = _parse_optional_int(data_a.get("monthly_chat_used"))
            monthly_image_quota = _parse_optional_int(data_a.get("monthly_image_quota"))
            monthly_image_used = _parse_optional_int(data_a.get("monthly_image_used"))

            if plan_name:
                has_quota_field = monthly_image_quota is not None or monthly_chat_quota is not None
                img_exhausted = (
                    monthly_image_quota is not None
                    and int(monthly_image_used or 0) >= monthly_image_quota
                )
                chat_exhausted = (
                    monthly_chat_quota is not None
                    and int(monthly_chat_used or 0) >= monthly_chat_quota
                )
                low_balance = (
                    ((img_exhausted or chat_exhausted) and remaining <= 1.0)
                    if has_quota_field
                    else (remaining <= 1.0)
                )
            else:
                low_balance = remaining <= 1.0

            balance_display = _format_plan_balance_display(
                plan_name,
                remaining,
                currency,
                monthly_image_used,
                monthly_image_quota,
            )
            username = ""
            for ukey in ("username", "nickname", "real_name", "account_name", "display_name", "mobile_masked"):
                uval = str(data_a.get(ukey) or "").strip()
                if uval:
                    username = uval
                    break
            mobile_masked = str(data_a.get("mobile_masked") or "").strip()
            return {
                "ok": True,
                "remaining": round(remaining, 4),
                "currency": currency,
                "balance_display": balance_display,
                "low_balance": low_balance,
                "topup_url": topup if topup.lower().startswith(("http://", "https://")) else "",
                "source": "portal_balance",
                "error": "",
                "username": username,
                "mobile_masked": mobile_masked,
                "plan": plan,
                "plan_name": plan_name,
                "expires_at": expires_at,
                "max_account_slots": max_account_slots,
                "allow_global_platforms": allow_global_platforms,
                "monthly_chat_quota": monthly_chat_quota,
                "monthly_chat_used": monthly_chat_used,
                "monthly_image_quota": monthly_image_quota,
                "monthly_image_used": monthly_image_used,
            }
    except Exception as exc:
        last_error = str(exc)

    # Protocol B: One API / New API billing endpoints
    try:
        sub_data = _get_json(f"{v1_base}/dashboard/billing/subscription")
        hard_limit_raw = sub_data.get("hard_limit_usd")
        if hard_limit_raw is None:
            hard_limit_raw = sub_data.get("system_hard_limit_usd")
        if hard_limit_raw is not None and not isinstance(hard_limit_raw, bool):
            hard_limit = float(hard_limit_raw)
            total_usage_cents = 0.0
            try:
                usage_data = _get_json(f"{v1_base}/dashboard/billing/usage")
                raw_usage = usage_data.get("total_usage")
                if raw_usage is not None and not isinstance(raw_usage, bool):
                    total_usage_cents = float(raw_usage)
            except Exception:
                total_usage_cents = 0.0
            remaining = max(0.0, hard_limit - (total_usage_cents / 100.0))
            currency = str(sub_data.get("currency") or "$").strip() or "$"
            return {
                "ok": True,
                "remaining": round(remaining, 4),
                "currency": currency,
                "balance_display": _format_balance_display(remaining, currency),
                "low_balance": remaining <= 1.0,
                "topup_url": "",
                "source": "oneapi_billing",
                "error": "",
                **empty_plan,
            }
    except Exception as exc:
        last_error = str(exc)

    return {
        "ok": False,
        "remaining": None,
        "currency": "¥",
        "balance_display": "",
        "low_balance": False,
        "topup_url": "",
        "source": "",
        "error": last_error or "无法读取网关余额",
        **empty_plan,
    }


def parse_multipart_form_data(
    content_type: str,
    raw_body: bytes,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Pure-stdlib multipart/form-data parser (Python 3.14 safe; zero `cgi` usage)."""
    ct = str(content_type or "")
    m_bound = re.search(r'boundary=(?:"([^"]+)"|([^\s;]+))', ct, flags=re.IGNORECASE)
    if not m_bound:
        raise ValueError("Missing multipart boundary in Content-Type")
    boundary = (m_bound.group(1) or m_bound.group(2) or "").strip()
    if not boundary:
        raise ValueError("Empty multipart boundary")

    delimiter = b"--" + boundary.encode("latin-1")
    chunks = raw_body.split(delimiter)
    fields: dict[str, str] = {}
    files: list[dict[str, Any]] = []

    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        elif chunk.startswith(b"\n"):
            chunk = chunk[1:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        elif chunk.endswith(b"\n"):
            chunk = chunk[:-1]
        if not chunk:
            continue

        sep = b"\r\n\r\n"
        sep_idx = chunk.find(sep)
        if sep_idx < 0:
            sep = b"\n\n"
            sep_idx = chunk.find(sep)
        if sep_idx < 0:
            continue

        header_bytes = chunk[:sep_idx]
        payload = chunk[sep_idx + len(sep) :]
        header_text = header_bytes.decode("utf-8", errors="replace")

        disposition = ""
        part_ct = "application/octet-stream"
        for hline in header_text.splitlines():
            if ":" not in hline:
                continue
            k, v = hline.split(":", 1)
            kl = k.strip().lower()
            if kl == "content-disposition":
                disposition = v.strip()
            elif kl == "content-type":
                part_ct = v.strip()

        m_name = re.search(r'name="([^"]+)"', disposition)
        if not m_name:
            continue
        field_name = m_name.group(1)

        filename = ""
        m_fn_star = re.search(r"filename\*=(?:UTF-8|utf-8)''([^\s;]+)", disposition)
        if m_fn_star:
            filename = urllib.parse.unquote(m_fn_star.group(1))
        else:
            m_fn = re.search(r'filename="([^"]*)"', disposition)
            if m_fn:
                filename = m_fn.group(1)

        if filename:
            files.append(
                {
                    "field_name": field_name,
                    "filename": filename,
                    "content_type": part_ct,
                    "data": payload,
                }
            )
        else:
            val = payload.decode("utf-8", errors="replace")
            if field_name in fields and field_name == "platforms":
                fields[field_name] = f"{fields[field_name]},{val}"
            else:
                fields[field_name] = val

    return fields, files
DEFAULT_TECH_RSS_FEEDS: list[dict[str, str]] = [
    {"name": "36氪", "url": "https://36kr.com/feed"},
    {"name": "少数派", "url": "https://sspai.com/feed"},
]
DEFAULT_TECH_KEYWORDS: list[str] = [
    "AI",
    "大模型",
    "芯片",
    "苹果",
    "OpenAI",
    "机器人",
    "算力",
    "开源",
    "科技",
    "智能体",
    "效率",
    "工具",
]

_INTRO_PREFIX_STRIP_RE = re.compile(
    r"^(?:我们是|我们做|我们专注|我们致力于|本公司|本项目|核心卖点是|核心卖点|主要卖点是|主要服务|主要面向|面向|专注|致力于|提供|希望突出|旨在打造|打造|一款|一个|帮助|适合|针对|通过|用于|围绕)+\s*"
)
_INTRO_STOPWORDS: frozenset[str] = frozenset(
    {
        "我们",
        "产品",
        "品牌",
        "项目",
        "默认项目",
        "测试项目",
        "用户",
        "人群",
        "客户",
        "卖点",
        "核心卖点",
        "介绍",
        "内容",
        "文章",
        "干货",
        "实用干货",
        "真实场景",
        "场景",
        "体验",
        "服务",
        "解决",
        "提升",
        "主要",
        "希望",
        "突出",
        "相关",
        "以及",
        "或者",
    }
)


def _parse_keyword_tokens(raw: Any, *, max_items: int = 12) -> list[str]:
    """Parse explicit keywords from list or delimited string (Chinese/English commas,顿号, semicolons, newlines)."""
    chunks: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            txt = str(item or "").strip()
            if txt:
                chunks.extend(re.split(r"[,，、;；\n\r]+", txt))
    elif isinstance(raw, str):
        txt = raw.strip()
        if txt:
            if re.search(r"[,，、;；\n\r]", txt):
                chunks.extend(re.split(r"[,，、;；\n\r]+", txt))
            else:
                # Space-separated tokens when no explicit delimiter is provided
                parts = [p.strip() for p in re.split(r"\s+", txt) if p.strip()]
                if len(parts) > 1 and any(re.search(r"[\u4e00-\u9fff]", p) for p in parts):
                    chunks.extend(parts)
                else:
                    chunks.append(txt)

    out: list[str] = []
    seen_low: set[str] = set()
    for ch in chunks:
        cleaned = str(ch or "").strip().lstrip("#").strip()
        if not cleaned or len(cleaned) > 32:
            continue
        low = cleaned.lower()
        if low in seen_low:
            continue
        seen_low.add(low)
        out.append(cleaned)
        if len(out) >= max_items:
            break
    return out


def _normalize_product_brief_update(
    existing_brief: dict[str, Any] | None,
    incoming_brief: dict[str, Any],
) -> dict[str, Any]:
    """Shallow-merge incoming product_brief into existing_brief without losing daily_publish_limits/hot_feeds."""
    merged: dict[str, Any] = dict(existing_brief) if isinstance(existing_brief, dict) else {}
    merged.update(incoming_brief)

    if "intro" in incoming_brief:
        intro_clean = str(incoming_brief.get("intro") or "").strip()[:2000]
        merged["intro"] = intro_clean
        explicit_pos = str(incoming_brief.get("positioning") or "").strip() if "positioning" in incoming_brief else ""
        if explicit_pos:
            merged["positioning"] = explicit_pos[:200]
        elif intro_clean:
            first_sent = next(
                (seg.strip() for seg in re.split(r"[。！？!?;\n\r]+", intro_clean) if seg.strip()),
                intro_clean,
            )
            merged["positioning"] = first_sent[:120]

    if "keywords" in incoming_brief:
        merged["keywords"] = _parse_keyword_tokens(incoming_brief.get("keywords"), max_items=12)

    if "platform_prefs" in incoming_brief:
        existing_prefs = (
            existing_brief.get("platform_prefs")
            if isinstance(existing_brief, dict) and isinstance(existing_brief.get("platform_prefs"), dict)
            else {}
        )
        merged_prefs = dict(existing_prefs)
        raw_prefs = incoming_brief.get("platform_prefs")
        if isinstance(raw_prefs, dict):
            valid_scopes = {"upload", "hot", "benchmarks", "original", "weekly"}
            for scope, entry in raw_prefs.items():
                sk = str(scope).strip().lower()
                if sk not in valid_scopes:
                    continue
                if entry is None:
                    merged_prefs.pop(sk, None)
                    continue
                if isinstance(entry, dict):
                    remember = bool(entry.get("remember", False))
                    raw_pl = entry.get("platforms")
                    cleaned_pl = list(
                        dict.fromkeys(
                            str(p).strip().lower()
                            for p in (raw_pl if isinstance(raw_pl, list) else [])
                            if str(p).strip().lower() in SUPPORTED_PLATFORMS
                        )
                    )
                    x_lang_val = "zh" if str(entry.get("x_lang") or "en").strip().lower() == "zh" else "en"
                    merged_prefs[sk] = {
                        "remember": remember,
                        "platforms": cleaned_pl,
                        "x_lang": x_lang_val,
                    }
        merged["platform_prefs"] = merged_prefs

    return merged


def extract_project_hot_keywords(
    project_name: str,
    brief: dict[str, Any] | None,
) -> list[str]:
    """Extract 3~6 relevant hot-trend search keywords from explicit keywords or project intro; fallback to tech defaults."""
    b = brief if isinstance(brief, dict) else {}
    explicit = _parse_keyword_tokens(b.get("keywords"), max_items=12)
    if explicit:
        return explicit

    raw_fields: list[str] = []
    for key in ("intro", "positioning", "selling_points", "target_audience"):
        val = b.get(key)
        if isinstance(val, list):
            raw_fields.extend(str(x).strip() for x in val if str(x).strip())
        elif isinstance(val, str) and val.strip():
            raw_fields.append(val.strip())

    if not raw_fields:
        return list(DEFAULT_TECH_KEYWORDS)

    pname = str(project_name or "").strip()
    if pname and pname not in _INTRO_STOPWORDS:
        raw_fields.append(pname)

    candidates: list[str] = []
    seen_low: set[str] = set()

    def _add_term(term: str) -> None:
        t = str(term or "").strip(" -—·•：:，,。！？!?\"'()（）[]【】「」《》#")
        t = _INTRO_PREFIX_STRIP_RE.sub("", t).strip()
        t = re.sub(r"(?:人群|用户|场景|体验|模式|产品|方案|工具)?$", lambda m: m.group(0), t).strip()
        if len(t) < 2 or len(t) > 14:
            return
        if t in _INTRO_STOPWORDS or t.lower() in seen_low:
            return
        seen_low.add(t.lower())
        candidates.append(t)

    for text in raw_fields:
        for seg in re.split(r"[，,。！？!?；;：:、（）()【】\[\]「」《》\"'\n\r\t|/+]+", text):
            seg_clean = _INTRO_PREFIX_STRIP_RE.sub("", seg.strip()).strip()
            if not seg_clean:
                continue
            if 2 <= len(seg_clean) <= 14:
                _add_term(seg_clean)
                if len(candidates) >= 6:
                    break
            else:
                # Split longer clauses by conjunctions or spaces
                sub_parts = re.split(r"(?:以及|并且|还有|主要|适合|面向|用于|针对|帮助|通过|和|与|\s+)", seg_clean)
                for sp in sub_parts:
                    _add_term(sp)
                    if len(candidates) >= 6:
                        break
        if len(candidates) >= 6:
            break

    return candidates[:6] if candidates else list(DEFAULT_TECH_KEYWORDS)


def suggest_project_keywords_with_ai(
    project_name: str,
    intro: str,
    *,
    dry_run: bool = False,
    timeout_s: float = 15.0,
) -> tuple[list[str], str]:
    """Generate 6~8 hot-trend search keywords from project name + intro via LLM, with local fallback."""
    clean_name = str(project_name or "").strip()
    clean_intro = str(intro or "").strip()[:2000]
    fallback_kws = extract_project_hot_keywords(clean_name, {"intro": clean_intro})[:8]
    if dry_run:
        return fallback_kws, "local_extract"

    api_key, base_url, model = resolve_llm_credentials()
    if not api_key or not base_url:
        return fallback_kws, "local_extract"

    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": model or "deepseek-chat",
        "temperature": 0.4,
        "max_tokens": 220,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是资深全平台内容增长与热点选题专家。请根据用户提供的项目名称与产品介绍，"
                    "提炼 6~8 个最适合在全网搜索实时热点、匹配自媒体爆款选题的精准中文/行业短关键词（每个 2~8 字），"
                    "覆盖核心品类、应用场景、目标人群痛点与行业趋势。"
                    '严格只返回 JSON 对象：{"keywords": ["词1", "词2", ...]}，不要输出任何额外解释，'
                    "避免出现空泛词（如产品、卖点、介绍、品牌、用户）。"
                ),
            },
            {
                "role": "user",
                "content": f"项目名称：{clean_name or '未命名项目'}\n项目与产品介绍：{clean_intro}",
            },
        ],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = (
            raw.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )
        content = str(content or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", content)
            content = re.sub(r"\s*```$", "", content).strip()
        parsed_kws: list[str] = []
        try:
            obj = json.loads(content)
            if isinstance(obj, dict) and isinstance(obj.get("keywords"), list):
                parsed_kws = _parse_keyword_tokens(obj.get("keywords"), max_items=8)
            elif isinstance(obj, list):
                parsed_kws = _parse_keyword_tokens(obj, max_items=8)
        except ValueError:
            parsed_kws = _parse_keyword_tokens(content, max_items=8)
        if len(parsed_kws) >= 2:
            return parsed_kws, "ai"
    except Exception:
        pass
    return fallback_kws, "local_extract"


DEFAULT_SCHEDULE_CONFIG: dict[str, Any] = {
    "enabled": True,
    "mode": "daily_window",
    "window_start": "09:30",
    "window_end": "11:30",
    "interval_hours": 2,
    "random_delay_minutes": 45,
    "project_id": "petenna",
    "platforms": "douyin,channels",
    "video_mode": "story_broll",
    "published_date_filter": "recent2d",
    "max_articles": 0,
    "task_name": "SocialGrowthDailyAutoDraft",
}
_SAFE_SCHED_TOKEN_RE = re.compile(r"^[A-Za-z0-9_,\-]+$")


def _parse_hhmm_to_minutes(raw: Any) -> int | None:
    text = str(raw or "").strip()
    m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", text)
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _format_minutes_hhmm(total_minutes: int) -> str:
    clamped = max(0, min(1439, int(total_minutes)))
    return f"{clamped // 60:02d}:{clamped % 60:02d}"


def _sanitize_sched_token(raw: Any, default: str) -> str:
    text = str(raw or "").strip()
    if not text or not _SAFE_SCHED_TOKEN_RE.match(text):
        return default
    return text


def normalize_schedule_config(
    raw: dict[str, Any] | None,
    *,
    fallback_project_id: str = "petenna",
    strict: bool = False,
) -> dict[str, Any]:
    src = dict(DEFAULT_SCHEDULE_CONFIG)
    if fallback_project_id:
        src["project_id"] = _sanitize_sched_token(fallback_project_id, "petenna")
    if isinstance(raw, dict):
        src.update(raw)

    mode = str(src.get("mode") or "daily_window").strip().lower()
    if mode not in ("daily_window", "active_interval"):
        if strict:
            raise ValueError("不支持的定时模式，仅支持 daily_window 或 active_interval")
        mode = "daily_window"

    start_min = _parse_hhmm_to_minutes(src.get("window_start"))
    end_min = _parse_hhmm_to_minutes(src.get("window_end"))
    if start_min is None:
        if strict:
            raise ValueError("开始时间格式无效，请使用 HH:MM（例如 09:30）")
        start_min = 9 * 60 + 30
    if end_min is None:
        if strict:
            raise ValueError("结束时间格式无效，请使用 HH:MM（例如 11:30）")
        end_min = 11 * 60 + 30 if mode == "daily_window" else 21 * 60
    if end_min <= start_min:
        if strict:
            raise ValueError("结束时间必须晚于开始时间")
        end_min = min(1439, start_min + 60)

    try:
        interval_hours = int(src.get("interval_hours", 2))
    except (TypeError, ValueError):
        interval_hours = 2
    interval_hours = max(1, min(12, interval_hours))

    try:
        random_delay_minutes = int(src.get("random_delay_minutes", 45))
    except (TypeError, ValueError):
        random_delay_minutes = 45
    random_delay_minutes = max(0, min(180, random_delay_minutes))

    try:
        max_articles = int(src.get("max_articles", 0))
    except (TypeError, ValueError):
        max_articles = 0
    max_articles = max(0, min(50, max_articles))

    return {
        "enabled": bool(src.get("enabled", True)),
        "mode": mode,
        "window_start": _format_minutes_hhmm(start_min),
        "window_end": _format_minutes_hhmm(end_min),
        "interval_hours": interval_hours,
        "random_delay_minutes": random_delay_minutes,
        "project_id": _sanitize_sched_token(src.get("project_id"), _sanitize_sched_token(fallback_project_id, "petenna")),
        "platforms": _sanitize_sched_token(src.get("platforms"), "douyin,channels"),
        "video_mode": _sanitize_sched_token(src.get("video_mode"), "story_broll"),
        "published_date_filter": _sanitize_sched_token(src.get("published_date_filter"), "recent2d"),
        "max_articles": max_articles,
        "task_name": _sanitize_sched_token(src.get("task_name"), "SocialGrowthDailyAutoDraft"),
    }


def describe_schedule_config(cfg: dict[str, Any]) -> tuple[int, str]:
    start_min = _parse_hhmm_to_minutes(cfg.get("window_start")) or 570
    end_min = _parse_hhmm_to_minutes(cfg.get("window_end")) or 690
    span_min = max(1, min(720, end_min - start_min))
    if not cfg.get("enabled", True):
        return 0, "Windows 定时任务已关闭（不影响手动抓取、洗稿和去发布）"
    if cfg.get("mode") == "active_interval":
        delay_m = max(0, min(180, int(cfg.get("random_delay_minutes", 45))))
        ih = max(1, min(12, int(cfg.get("interval_hours", 2))))
        return (
            delay_m,
            f"每天 {cfg['window_start']} ~ {cfg['window_end']} 内每 {ih} 小时触发，每次随机推迟 0~{delay_m} 分钟，非活跃时段自动静默",
        )
    return (
        span_min,
        f"每天 {cfg['window_start']} ~ {cfg['window_end']} 之间随机挑 1 个时间点自动启动（随机跨度 {span_min} 分钟），夜间绝不运行",
    )


def build_schedule_ps_args(
    script_path: Path,
    cfg: dict[str, Any],
    *,
    action: str = "install",
    skip_window_check: bool = False,
) -> list[str]:
    eff_delay, _ = describe_schedule_config(cfg)
    args = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
        "-Action",
        action,
        "-TaskName",
        str(cfg.get("task_name") or "SocialGrowthDailyAutoDraft"),
    ]
    if action in ("install", "run-now"):
        args.extend(
            [
                "-Mode",
                str(cfg["mode"]),
                "-WindowStart",
                str(cfg["window_start"]),
                "-WindowEnd",
                str(cfg["window_end"]),
                "-IntervalHours",
                str(cfg["interval_hours"]),
                "-RandomDelayMinutes",
                str(eff_delay),
                "-Project",
                str(cfg["project_id"]),
                "-MaxArticles",
                str(cfg["max_articles"]),
                "-PublishedDateFilter",
                str(cfg["published_date_filter"]),
                "-Platforms",
                str(cfg["platforms"]),
                "-VideoMode",
                str(cfg["video_mode"]),
            ]
        )
        if action == "run-now" and skip_window_check:
            args.append("-SkipWindowCheck")
    return args


def query_windows_schedule_status(task_name: str, *, dry_run: bool = False) -> dict[str, Any]:
    safe_name = _sanitize_sched_token(task_name, "SocialGrowthDailyAutoDraft")
    if dry_run or os.name != "nt":
        return {
            "installed": False,
            "state": "dry_run" if dry_run else "unsupported_os",
            "next_run_time": "",
            "last_run_time": "",
            "random_delay": "",
            "interval": "",
            "duration": "",
        }
    ps_snippet = (
        f"$t = Get-ScheduledTask -TaskName '{safe_name}' -ErrorAction SilentlyContinue; "
        "if (-not $t) { @{ installed = $false; state = 'not_installed'; next_run_time = ''; last_run_time = ''; random_delay = ''; interval = ''; duration = '' } | ConvertTo-Json -Compress; exit 0 }; "
        f"$i = Get-ScheduledTaskInfo -TaskName '{safe_name}' -ErrorAction SilentlyContinue; "
        "$tr = $t.Triggers | Select-Object -First 1; "
        "$nxt = if ($i -and $i.NextRunTime) { $i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { '' }; "
        "$lst = if ($i -and $i.LastRunTime -and $i.LastRunTime.Year -gt 1999) { $i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { '' }; "
        "@{ installed = $true; state = [string]$t.State; next_run_time = $nxt; last_run_time = $lst; "
        "random_delay = if ($tr) { [string]$tr.RandomDelay } else { '' }; "
        "interval = if ($tr -and $tr.Repetition) { [string]$tr.Repetition.Interval } else { '' }; "
        "duration = if ($tr -and $tr.Repetition) { [string]$tr.Repetition.Duration } else { '' } "
        "} | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_snippet],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        raw_out = (proc.stdout or "").strip()
        if proc.returncode == 0 and raw_out:
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                return parsed
    except Exception:
        pass
    return {
        "installed": False,
        "state": "unknown",
        "next_run_time": "",
        "last_run_time": "",
        "random_delay": "",
        "interval": "",
        "duration": "",
    }


def resolve_normal_browser_executable(browser_kind: str) -> str:
    """Locate ordinary system Edge or Chrome executable (never Playwright Chromium)."""
    kind = str(browser_kind or "").strip().lower()
    if kind == "chrome":
        candidates = [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
        return shutil.which("chrome") or shutil.which("google-chrome") or ""
    if kind == "edge":
        candidates = [
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
        return shutil.which("msedge") or ""
    return ""


def discover_local_browser_profiles() -> list[dict[str, Any]]:
    """Read-only scan of normal Edge & Chrome profile names from Local State (zero cookies/secrets)."""
    profiles: list[dict[str, Any]] = []
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    specs = (
        ("chrome", "Chrome", local_app / "Google" / "Chrome" / "User Data" / "Local State"),
        ("edge", "Edge", local_app / "Microsoft" / "Edge" / "User Data" / "Local State"),
    )
    for kind, title, local_state in specs:
        exe = resolve_normal_browser_executable(kind)
        if not local_state.is_file():
            if exe:
                profiles.append(
                    {
                        "spec": f"{kind}:Default",
                        "browser": kind,
                        "profile_dir": "Default",
                        "display_name": "默认配置",
                        "label": f"{title} · 默认配置 (Default)",
                        "installed": True,
                    }
                )
            continue
        try:
            raw = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
            cache = (raw.get("profile") or {}).get("info_cache") or {}
        except (OSError, ValueError, AttributeError):
            cache = {}
        seen: set[str] = set()
        for dir_name in sorted(cache.keys(), key=lambda x: (0 if x == "Default" else 1, x)):
            try:
                spec = normalize_browser_profile_spec(f"{kind}:{dir_name}")
            except ValueError:
                continue
            if spec in seen:
                continue
            seen.add(spec)
            meta = cache.get(dir_name) or {}
            short_name = str(meta.get("shortcut_name") or meta.get("name") or dir_name).strip()
            profiles.append(
                {
                    "spec": spec,
                    "browser": kind,
                    "profile_dir": dir_name,
                    "display_name": short_name,
                    "label": f"{title} · {short_name} ({dir_name})",
                    "installed": bool(exe),
                }
            )
    return profiles


def launch_normal_browser_profile(
    browser_profile_spec: str,
    url: str,
    *,
    clean_profiles_root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Launch ordinary Edge/Chrome with dedicated profile or isolated --user-data-dir ONLY (STRICTLY ZERO --remote-debugging-port / CDP)."""
    clean_spec = normalize_browser_profile_spec(browser_profile_spec)
    if not clean_spec:
        return {"ok": False, "launched": False, "error": "未绑定浏览器配置"}
    browser_kind, profile_dir = clean_spec.split(":", 1)
    is_isolated = browser_kind in ("isolated_chrome", "isolated_edge")
    real_kind = "chrome" if "chrome" in browser_kind else "edge"
    exe = resolve_normal_browser_executable(real_kind)
    if is_isolated:
        root_dir = (clean_profiles_root or Path("data/clean_profiles")).resolve()
        safe_leaf = re.sub(r"[^A-Za-z0-9._-]+", "_", profile_dir).strip("._") or "default"
        isolated_dir = (root_dir / f"{real_kind}__{safe_leaf}").resolve()
        if not dry_run:
            isolated_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            exe or f"{real_kind}.exe",
            f"--user-data-dir={isolated_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            str(url or ""),
        ]
    else:
        cmd = [exe or f"{real_kind}.exe", f"--profile-directory={profile_dir}", str(url or "")]
    if dry_run:
        return {
            "ok": True,
            "launched": False,
            "dry_run": True,
            "zero_cdp": True,
            "isolated_window": is_isolated,
            "browser": real_kind,
            "profile_dir": profile_dir,
            "browser_profile": clean_spec,
            "command_preview": cmd,
        }
    if not exe:
        return {
            "ok": False,
            "launched": False,
            "zero_cdp": True,
            "isolated_window": is_isolated,
            "browser": real_kind,
            "profile_dir": profile_dir,
            "browser_profile": clean_spec,
            "error": f"本机未找到 {real_kind} 浏览器可执行文件",
        }
    try:
        creationflags = 0
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        return {
            "ok": True,
            "launched": True,
            "dry_run": False,
            "zero_cdp": True,
            "isolated_window": is_isolated,
            "browser": real_kind,
            "profile_dir": profile_dir,
            "browser_profile": clean_spec,
            "command_preview": cmd,
        }
    except OSError as exc:
        return {
            "ok": False,
            "launched": False,
            "zero_cdp": True,
            "isolated_window": is_isolated,
            "browser": real_kind,
            "profile_dir": profile_dir,
            "browser_profile": clean_spec,
            "error": str(exc),
        }


class ConsoleConfig:
    def __init__(
        self,
        *,
        repo_root: Path,
        db_path: Path,
        config_flag: Path,
        drafts_root: Path,
        media_root: Path,
        profile_root: Path,
        ui_html_path: Path,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.db_path = db_path.resolve()
        self.config_flag = config_flag.resolve()
        self.drafts_root = drafts_root.resolve()
        self.media_root = media_root.resolve()
        self.profile_root = profile_root.resolve()
        self.ui_html_path = ui_html_path.resolve()
        self.schedule_config_path = self.db_path.parent / "schedule_config.json"

    def read_schedule_config(self, fallback_project_id: str = "petenna") -> dict[str, Any]:
        raw: dict[str, Any] | None = None
        if self.schedule_config_path.is_file():
            try:
                loaded = json.loads(self.schedule_config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, json.JSONDecodeError):
                raw = None
        return normalize_schedule_config(raw, fallback_project_id=fallback_project_id, strict=False)

    def write_schedule_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        clean = normalize_schedule_config(cfg, strict=True)
        self.schedule_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.schedule_config_path.write_text(
            json.dumps(clean, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return clean

    def ensure_seeded(self) -> None:
        with ProjectStore(self.db_path) as store:
            if not store.list_projects():
                example_path = self.repo_root / "content" / "project.example.json"
                if example_path.is_file():
                    data = json.loads(example_path.read_text(encoding="utf-8"))
                    store.upsert_project(data)

    def read_switch(self) -> bool:
        if not self.config_flag.is_file():
            return True
        return self.config_flag.read_text(encoding="utf-8").strip() == "1"

    def write_switch(self, enabled: bool) -> bool:
        self.config_flag.parent.mkdir(parents=True, exist_ok=True)
        self.config_flag.write_text("1\n" if enabled else "0\n", encoding="utf-8")
        return enabled

    def resolve_safe_asset(self, raw_path: str) -> Path | None:
        """Resolve asset path strictly within drafts_root or media_root; reject traversal."""
        cleaned = (raw_path or "").strip()
        if not cleaned or "\x00" in cleaned:
            return None
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = self.repo_root / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            return None

        allowed = False
        for base in (self.drafts_root, self.media_root):
            try:
                resolved.relative_to(base)
                allowed = True
                break
            except ValueError:
                continue
        if not allowed:
            return None
        if resolved.suffix.lower() not in ALLOWED_ASSET_SUFFIXES:
            return None
        return resolved


MAX_CONCURRENT_MEDIA_JOBS = 2
MAX_CONCURRENT_VIDEO_JOBS = 1
SAFE_MANUAL_DEFAULT_PLATFORMS: frozenset[str] = frozenset({"xiaohongshu"})
HANDOFF_TTL_SECONDS = 900
PLATFORM_CREATOR_URLS: dict[str, str] = {
    "xiaohongshu": "https://creator.xiaohongshu.com/publish/publish?target=image",
    "wechat": "https://mp.weixin.qq.com/",
    "douyin": "https://creator.douyin.com/creator-micro/content/upload",
    "channels": "https://channels.weixin.qq.com/platform/post/create",
    "zhihu": "https://zhuanlan.zhihu.com/write",
    "bilibili": "https://member.bilibili.com/platform/upload/video/frame",
    "toutiao": "https://mp.toutiao.com/profile_v4/graphic/publish",
    "x": "https://x.com/compose/post",
    "facebook": "https://www.facebook.com/",
    "linkedin": "https://www.linkedin.com/feed/",
    "threads": "https://www.threads.net/",
    "instagram": "https://www.instagram.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
}
EXTENSION_PENDING_DRAFT_STATUSES: tuple[str, ...] = (
    "draft_generated",
    "pending_upload",
    "needs_review",
)
ALLOWED_EXTENSION_LOCAL_ORIGINS: frozenset[str] = frozenset(
    {
        "http://127.0.0.1:8787",
        "http://localhost:8787",
    }
)
_EXTENSION_ORIGIN_RE = re.compile(
    r"^(?:chrome-extension|extension)://[a-z0-9][a-z0-9._-]{0,127}$"
)


def is_allowed_extension_origin(origin: str) -> bool:
    """Strictly allow only local Chrome/Edge extension origins and loopback 8787 console origins."""
    raw = str(origin or "").strip().lower()
    if not raw:
        return False
    if raw in ALLOWED_EXTENSION_LOCAL_ORIGINS:
        return True
    return bool(_EXTENSION_ORIGIN_RE.match(raw))


class ConsoleHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], config: ConsoleConfig) -> None:
        self.console_config = config
        self.generating_draft_ids: set[int] = set()
        self.queued_draft_ids: list[int] = []
        self.running_draft_ids: set[int] = set()
        self.generating_errors: dict[int, str] = {}
        self.generating_lock = threading.Lock()
        self.bundle_locks: dict[str, threading.Lock] = {}
        self._media_inflight: int = 0
        self._video_inflight: int = 0
        self.media_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_MEDIA_JOBS,
            thread_name_prefix="sg-media",
        )
        self.video_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_VIDEO_JOBS,
            thread_name_prefix="sg-video",
        )
        self.writing_jobs: dict[str, dict[str, Any]] = {}
        self.writing_jobs_lock = threading.Lock()
        self.writing_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="sg-write",
        )
        self.gateway_allow_global_platforms: bool | None = None
        self.active_handoff: dict[str, Any] | None = None
        super().__init__(server_address, ConsoleRequestHandler)

    def get_bundle_lock(self, key: str) -> threading.Lock:
        norm = str(key or "").strip().lower()
        with self.generating_lock:
            lock = self.bundle_locks.get(norm)
            if lock is None:
                lock = threading.Lock()
                self.bundle_locks[norm] = lock
            return lock

    def submit_media_job(
        self,
        draft_ids: list[int],
        fn: Any,
        *,
        is_video: bool = False,
    ) -> int:
        """Enqueue a background media job into bounded pools (returns 1-based queue position, 0 if running immediately)."""
        clean_ids = [int(d) for d in draft_ids if int(d) > 0]
        with self.generating_lock:
            if is_video:
                self._video_inflight += 1
                queue_pos = max(0, self._video_inflight - MAX_CONCURRENT_VIDEO_JOBS)
            else:
                self._media_inflight += 1
                queue_pos = max(0, self._media_inflight - MAX_CONCURRENT_MEDIA_JOBS)
            for did in clean_ids:
                self.generating_draft_ids.add(did)
                self.generating_errors.pop(did, None)
                if queue_pos > 0:
                    if did not in self.queued_draft_ids:
                        self.queued_draft_ids.append(did)
                else:
                    self.running_draft_ids.add(did)

        def _wrapped() -> None:
            with self.generating_lock:
                for did in clean_ids:
                    if did in self.queued_draft_ids:
                        self.queued_draft_ids.remove(did)
                    self.running_draft_ids.add(did)
            try:
                fn()
            except Exception as exc:
                with self.generating_lock:
                    for did in clean_ids:
                        self.generating_errors[did] = str(exc)
            finally:
                with self.generating_lock:
                    if is_video:
                        self._video_inflight = max(0, self._video_inflight - 1)
                    else:
                        self._media_inflight = max(0, self._media_inflight - 1)
                    for did in clean_ids:
                        self.running_draft_ids.discard(did)
                        if did in self.queued_draft_ids:
                            self.queued_draft_ids.remove(did)
                        self.generating_draft_ids.discard(did)

        executor = self.video_executor if is_video else self.media_executor
        executor.submit(_wrapped)
        return queue_pos

    @staticmethod
    def _snapshot_writing_job(job: dict[str, Any], now_ts: float | None = None) -> dict[str, Any]:
        ts = time.time() if now_ts is None else now_ts
        started = float(job.get("started_at") or ts)
        finished = job.get("finished_at")
        elapsed = max(0.0, (float(finished) if finished else ts) - started)
        snap = dict(job)
        snap["elapsed_s"] = round(elapsed, 1)
        return snap

    def find_active_writing_job(
        self,
        project_id: str,
        *,
        dedup_key: str = "",
        title: str = "",
        kind: str = "",
    ) -> dict[str, Any] | None:
        now_ts = time.time()
        clean_dedup = str(dedup_key or "").strip().lower()
        clean_title = re.sub(r"\s+", " ", str(title or "").strip()).lower()
        with self.writing_jobs_lock:
            for existing in self.writing_jobs.values():
                if existing.get("project_id") != project_id:
                    continue
                if existing.get("status") not in ("queued", "running"):
                    continue
                if kind and existing.get("kind") != kind:
                    continue
                ex_dedup = str(existing.get("dedup_key") or "").strip().lower()
                ex_title = re.sub(r"\s+", " ", str(existing.get("title") or "").strip()).lower()
                if (clean_dedup and ex_dedup == clean_dedup) or (clean_title and ex_title == clean_title):
                    return self._snapshot_writing_job(existing, now_ts)
        return None

    def start_writing_job(
        self,
        project_id: str,
        *,
        kind: str,
        title: str,
        dedup_key: str,
        platforms: list[str],
        fn: Any,
    ) -> tuple[dict[str, Any], bool]:
        """Submit a persistent background AI writing job (deduplicates active jobs with same dedup_key or title)."""
        now_ts = time.time()
        clean_dedup = str(dedup_key or title or "").strip()
        clean_dedup_low = clean_dedup.lower()
        clean_title_low = re.sub(r"\s+", " ", str(title or "").strip()).lower()
        with self.writing_jobs_lock:
            for existing in self.writing_jobs.values():
                if existing.get("project_id") != project_id or existing.get("status") not in ("queued", "running"):
                    continue
                ex_dedup_low = str(existing.get("dedup_key") or "").strip().lower()
                ex_title_low = re.sub(r"\s+", " ", str(existing.get("title") or "").strip()).lower()
                if (clean_dedup_low and ex_dedup_low == clean_dedup_low) or (
                    kind == "hot_trend" and existing.get("kind") == "hot_trend" and clean_title_low and ex_title_low == clean_title_low
                ):
                    return self._snapshot_writing_job(existing, now_ts), True

            finished_ids = [
                jid
                for jid, j in sorted(
                    self.writing_jobs.items(),
                    key=lambda kv: float(kv[1].get("started_at") or 0.0),
                )
                if j.get("status") in ("completed", "failed")
            ]
            while len(finished_ids) > 25:
                old_id = finished_ids.pop(0)
                self.writing_jobs.pop(old_id, None)

            job_id = f"wj_{int(now_ts * 1000)}_{uuid.uuid4().hex[:6]}"
            job: dict[str, Any] = {
                "job_id": job_id,
                "project_id": project_id,
                "kind": str(kind or "hot_trend"),
                "title": str(title or "").strip()[:120],
                "dedup_key": clean_dedup,
                "platforms": list(platforms),
                "platform_count": len(platforms),
                "status": "queued",
                "stage": "已加入后台队列，即将开始 AI 写作...",
                "progress": 5,
                "started_at": now_ts,
                "finished_at": None,
                "created_count": 0,
                "platforms_generated": [],
                "notice": "",
                "error": "",
                "dismissed": False,
            }
            self.writing_jobs[job_id] = job
            initial_snap = self._snapshot_writing_job(job, now_ts)

        def _progress(stage: str, pct: int) -> None:
            with self.writing_jobs_lock:
                cur = self.writing_jobs.get(job_id)
                if not cur or cur.get("status") in ("completed", "failed"):
                    return
                cur["status"] = "running"
                if stage:
                    cur["stage"] = str(stage)
                cur["progress"] = max(int(cur.get("progress") or 0), min(99, max(5, int(pct))))

        def _run_bg() -> None:
            _progress("正在启动 AI 多平台写作...", 10)
            try:
                res = fn(_progress) or {}
                created_list = res.get("created_drafts") if isinstance(res.get("created_drafts"), list) else []
                plats_gen = (
                    list(res.get("platforms_generated"))
                    if isinstance(res.get("platforms_generated"), list)
                    else [str(d.get("platform") or "") for d in created_list if isinstance(d, dict)]
                )
                with self.writing_jobs_lock:
                    cur = self.writing_jobs.get(job_id)
                    if cur is not None:
                        cur["status"] = "completed"
                        cur["progress"] = 100
                        cur["finished_at"] = time.time()
                        cur["created_count"] = len(created_list)
                        cur["platforms_generated"] = [p for p in plats_gen if p]
                        cur["notice"] = str(res.get("notice") or "")
                        cur["stage"] = f"已完成！共生成 {len(created_list)} 篇草稿并自动同步至「草稿发布」"
            except Exception as exc:
                with self.writing_jobs_lock:
                    cur = self.writing_jobs.get(job_id)
                    if cur is not None:
                        cur["status"] = "failed"
                        cur["finished_at"] = time.time()
                        cur["error"] = str(exc)
                        cur["stage"] = f"写作失败：{exc}"

        self.writing_executor.submit(_run_bg)
        return initial_snap, False

    def list_writing_jobs(self, project_id: str) -> list[dict[str, Any]]:
        now_ts = time.time()
        with self.writing_jobs_lock:
            items = [
                self._snapshot_writing_job(j, now_ts)
                for j in self.writing_jobs.values()
                if j.get("project_id") == project_id and not j.get("dismissed", False)
            ]
        items.sort(
            key=lambda x: (
                0 if x.get("status") in ("running", "queued") else 1,
                -float(x.get("started_at") or 0.0),
            )
        )
        return items[:10]

    def dismiss_writing_job(self, project_id: str, job_id: str) -> bool:
        with self.writing_jobs_lock:
            job = self.writing_jobs.get(job_id)
            if not job or job.get("project_id") != project_id:
                return False
            if job.get("status") in ("queued", "running"):
                return False
            job["dismissed"] = True
            return True

    def server_close(self) -> None:
        try:
            self.media_executor.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
        try:
            self.video_executor.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
        try:
            self.writing_executor.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
        super().server_close()


class ConsoleRequestHandler(BaseHTTPRequestHandler):
    server: ConsoleHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep console output quiet and avoid leaking request details during tests
        return

    @property
    def cfg(self) -> ConsoleConfig:
        return self.server.console_config

    def _send_cors_headers(self) -> None:
        origin = str(self.headers.get("Origin") or "").strip()
        if origin and is_allowed_extension_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header(
                "Access-Control-Allow-Methods",
                "GET, POST, PATCH, PUT, DELETE, OPTIONS",
            )
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
            self.send_header("Vary", "Origin")

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, data: bytes, content_type: str, status: int = HTTPStatus.OK) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:
        origin = str(self.headers.get("Origin") or "").strip()
        if origin and not is_allowed_extension_origin(origin):
            self.send_response(HTTPStatus.FORBIDDEN)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    # ------------------------------------------------------------------
    # GET routes
    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            if not self.cfg.ui_html_path.is_file():
                self._send_json({"error": "index.html not found"}, HTTPStatus.NOT_FOUND)
                return
            self._send_bytes(
                self.cfg.ui_html_path.read_bytes(),
                "text/html; charset=utf-8",
            )
            return

        if path == "/api/switch":
            self._send_json(
                {
                    "enabled": self.cfg.read_switch(),
                    "flag_path": str(self.cfg.config_flag),
                    "draft_only": DRAFT_ONLY,
                }
            )
            return

        if path == "/api/schedule":
            dry_flag = (query.get("dry_run") or [""])[0].strip().lower() in ("1", "true", "yes")
            self._handle_get_schedule(dry_run=dry_flag)
            return

        if path == "/api/browser-profiles":
            self._send_json(
                {
                    "ok": True,
                    "zero_cdp": True,
                    "profiles": discover_local_browser_profiles(),
                }
            )
            return

        if path == "/api/projects":
            with ProjectStore(self.cfg.db_path) as store:
                projects = store.list_projects()
            self._send_json({"projects": projects, "draft_only": DRAFT_ONLY})
            return

        if path == "/api/extension/status":
            self._handle_extension_status()
            return

        if path == "/api/system/version":
            self._handle_system_version()
            return

        if path == "/api/extension/drafts":
            self._handle_extension_drafts(query)
            return

        if path == "/api/extension/active-handoff":
            self._handle_extension_active_handoff(query)
            return

        if path == "/api/gateway/config":
            self._handle_get_gateway_config()
            return

        if path == "/api/gateway/balance":
            dry_flag = (query.get("dry_run") or [""])[0].strip().lower() in ("1", "true", "yes")
            self._handle_get_gateway_balance(dry_run=dry_flag)
            return

        if path == "/api/gateway/plans":
            dry_flag = (query.get("dry_run") or [""])[0].strip().lower() in ("1", "true", "yes")
            self._handle_get_gateway_plans(dry_run=dry_flag)
            return

        if path == "/api/notifications/webhook":
            self._handle_get_wecom_webhook()
            return

        if path == "/api/asset":
            raw_p = (query.get("path") or [""])[0]
            resolved = self.cfg.resolve_safe_asset(raw_p)
            if resolved is None:
                self._send_json({"error": "Forbidden asset path"}, HTTPStatus.FORBIDDEN)
                return
            if not resolved.is_file():
                self._send_json({"error": "Asset not found"}, HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(resolved))
            self._send_bytes(resolved.read_bytes(), ctype or "application/octet-stream")
            return

        parts = [p for p in path.strip("/").split("/") if p]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "overview":
            self._handle_project_overview(urllib.parse.unquote(parts[2]))
            return

        # GET /api/projects/<project_id>/platforms/live-status
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "platforms"
            and parts[4] == "live-status"
        ):
            pid = urllib.parse.unquote(parts[2])
            with ProjectStore(self.cfg.db_path) as store:
                if not store.get_project(pid):
                    self._send_json({"error": f"Project not found: {pid}"}, HTTPStatus.NOT_FOUND)
                    return
            live = probe_unified_browser_login_states(project_id=pid)
            proj_port = resolve_project_cdp_port(pid)
            proj_cdp_url = resolve_project_cdp_url(pid)
            platform_accounts = self._build_enriched_platform_accounts(
                pid,
                default_live=live,
                probe_matrix=True,
            )
            self._send_json(
                {
                    "ok": True,
                    "project_id": pid,
                    "cdp_port": proj_port,
                    "cdp_url": proj_cdp_url,
                    "platform_accounts": platform_accounts,
                    **live,
                }
            )
            return

        # GET /api/projects/<project_id>/accounts
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "accounts"
        ):
            self._handle_list_project_accounts(urllib.parse.unquote(parts[2]))
            return

        # GET /api/projects/<project_id>/comments?status=pending|replied|ignored|all&platform=all|domestic|global|<plat>&intent=all|high|normal|negative
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "comments"
        ):
            pid = urllib.parse.unquote(parts[2])
            st = (query.get("status", ["pending"])[0] or "pending").strip().lower()
            plat = (query.get("platform", ["all"])[0] or "all").strip().lower()
            intent = (query.get("intent", ["all"])[0] or "all").strip().lower()
            self._handle_list_comments(pid, status=st, platform=plat, intent=intent)
            return

        # GET /api/projects/<project_id>/original/memory
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "original"
            and parts[4] == "memory"
        ):
            self._handle_original_memory(urllib.parse.unquote(parts[2]))
            return

        # GET /api/projects/<project_id>/hot-trends/saved
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "hot-trends"
            and parts[4] == "saved"
        ):
            pid = urllib.parse.unquote(parts[2])
            with ProjectStore(self.cfg.db_path) as store:
                items = store.list_saved_hot_trends(pid)
            self._send_json({"project_id": pid, "items": items})
            return

        # GET /api/projects/<project_id>/benchmarks/items?account_id=...&range=today|10d|30d
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "benchmarks"
            and parts[4] == "items"
        ):
            pid = urllib.parse.unquote(parts[2])
            acc_id = (query.get("account_id") or [None])[0] or None
            range_mode = (query.get("range") or ["10d"])[0]
            try:
                with ProjectStore(self.cfg.db_path) as store:
                    items = store.list_benchmark_items(
                        pid, account_id=acc_id, range_mode=range_mode
                    )
                    gen_bm_urls, gen_bm_titles = self._collect_generated_benchmark_keys(store, pid)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            for it in items:
                nu = self._norm_hot_key(str(it.get("url") or ""))
                nt = self._norm_hot_key(str(it.get("title") or ""))
                linked = it.get("draft") if isinstance(it.get("draft"), dict) else None
                linked_real = bool(
                    linked
                    and (
                        str(linked.get("draft_dir") or "").strip()
                        or str(linked.get("status") or "") in ("in_draft_box", "published")
                    )
                )
                it["already_generated"] = bool(
                    linked_real
                    or (nu and nu in gen_bm_urls)
                    or (nt and nt in gen_bm_titles)
                )
            self._send_json(
                {
                    "project_id": pid,
                    "account_id": acc_id,
                    "range": range_mode,
                    "items": items,
                    "generated_keys": {
                        "urls": sorted(gen_bm_urls),
                        "titles": sorted(gen_bm_titles),
                    },
                }
            )
            return

        # GET /api/projects/<project_id>/writing-jobs
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "writing-jobs"
        ):
            pid = urllib.parse.unquote(parts[2])
            self._send_json(
                {
                    "project_id": pid,
                    "jobs": self.server.list_writing_jobs(pid),
                }
            )
            return

        # GET /api/drafts/<draft_id>/detail
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "drafts" and parts[3] == "detail":
            try:
                draft_id = int(parts[2])
            except ValueError:
                self._send_json({"error": "Invalid draft_id"}, HTTPStatus.BAD_REQUEST)
                return
            self._handle_draft_detail(draft_id)
            return

        self._send_json({"error": f"Not found: {path}"}, HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------
    # POST routes
    # ------------------------------------------------------------------
    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # Intercept multipart user-media upload BEFORE _read_json_body()
        parts_pre = [p for p in path.strip("/").split("/") if p]
        if (
            len(parts_pre) == 5
            and parts_pre[0] == "api"
            and parts_pre[1] == "projects"
            and parts_pre[3] == "original"
            and parts_pre[4] == "upload-media"
        ):
            self._handle_original_upload_media(urllib.parse.unquote(parts_pre[2]))
            return

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json({"error": f"Invalid JSON body: {exc}"}, HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/switch":
            enabled = bool(body.get("enabled", True))
            self.cfg.write_switch(enabled)
            self._send_json({"enabled": enabled, "flag_path": str(self.cfg.config_flag)})
            return

        if path == "/api/schedule":
            self._handle_save_schedule(body)
            return

        if path == "/api/schedule/run-now":
            self._handle_run_schedule_now(body)
            return

        if path == "/api/gateway/config":
            self._handle_set_gateway_config(body)
            return

        if path == "/api/gateway/claim-trial":
            self._handle_gateway_claim_trial(body)
            return

        if path == "/api/gateway/subscribe":
            self._handle_gateway_subscribe(body)
            return

        if path == "/api/notifications/webhook":
            self._handle_set_wecom_webhook(body)
            return

        if path == "/api/notifications/webhook/test":
            self._handle_test_wecom_webhook(body)
            return

        if path == "/api/extension/open-folder":
            self._handle_extension_open_folder(body)
            return

        if path == "/api/extension/start-handoff":
            self._handle_extension_start_handoff(body)
            return

        if path == "/api/extension/clear-handoff":
            self._handle_extension_clear_handoff()
            return

        if path == "/api/extension/complete-handoff":
            self._handle_extension_complete_handoff(body)
            return

        if path == "/api/system/update":
            self._handle_system_update(body)
            return

        if path == "/api/onboarding/quick-setup":
            self._handle_onboarding_quick_setup(body)
            return

        if path == "/api/keywords/suggest":
            self._handle_suggest_project_keywords(body)
            return

        if path == "/api/projects":
            try:
                proj_payload = dict(body) if isinstance(body, dict) else {}
                raw_pid = str(proj_payload.get("project_id") or "").strip()
                if not raw_pid:
                    raw_pid = f"Petenna_{uuid.uuid4().hex[:8]}"
                    proj_payload["project_id"] = raw_pid
                raw_brief = proj_payload.get("product_brief")
                brief_dict: dict[str, Any] = dict(raw_brief) if isinstance(raw_brief, dict) else {}
                top_intro = str(proj_payload.pop("intro", "") or proj_payload.pop("project_intro", "") or "").strip()
                intro_val = str(brief_dict.get("intro") or top_intro or "").strip()[:2000]
                if intro_val:
                    brief_dict["intro"] = intro_val
                    if not str(brief_dict.get("positioning") or "").strip():
                        first_seg = re.split(r"[。！？\n]", intro_val, maxsplit=1)[0].strip()
                        brief_dict["positioning"] = (first_seg or intro_val)[:120]
                    brief_dict["onboarding_completed"] = True
                if "keywords" in brief_dict:
                    brief_dict["keywords"] = _parse_keyword_tokens(brief_dict.get("keywords"), max_items=12)
                if brief_dict:
                    proj_payload["product_brief"] = brief_dict
                with ProjectStore(self.cfg.db_path) as store:
                    saved = store.upsert_project(proj_payload)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"project": saved}, HTTPStatus.CREATED)
            return

        parts = [p for p in path.strip("/").split("/") if p]

        # POST /api/projects/<project_id>/accounts
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "accounts":
            self._handle_add_project_account(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/accounts/<platform>/<account_id>/<action>
        if (
            len(parts) == 7
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "accounts"
            and parts[6] in ("open-browser", "update", "delete")
        ):
            pid = urllib.parse.unquote(parts[2])
            plat = urllib.parse.unquote(parts[4])
            aid = urllib.parse.unquote(parts[5])
            action = parts[6]
            if action == "open-browser":
                self._handle_account_open_browser(pid, plat, aid, body)
            elif action == "update":
                self._handle_update_project_account(pid, plat, aid, body)
            else:
                self._handle_delete_project_account(pid, plat, aid)
            return

        # POST /api/projects/<project_id>/rename
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "rename":
            self._handle_project_rename(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/drafts/archive-stale
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "drafts"
            and parts[4] == "archive-stale"
        ):
            self._handle_archive_stale_drafts(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/drafts/verify-boxes
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "drafts"
            and parts[4] == "verify-boxes"
        ):
            pid = urllib.parse.unquote(parts[2])
            with ProjectStore(self.cfg.db_path) as store:
                if not store.get_project(pid):
                    self._send_json({"error": f"Project not found: {pid}"}, HTTPStatus.NOT_FOUND)
                    return
            dry_run = bool(body.get("dry_run", False))
            lookback_hours = int(body.get("lookback_hours", 24))
            try:
                report = run_draft_box_audit(
                    project_id=pid,
                    db_path=self.cfg.db_path,
                    drafts_root=self.cfg.drafts_root,
                    dry_run=dry_run,
                    lookback_hours=lookback_hours,
                )
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_json(report)
            return

        # POST /api/comments/<comment_id>/status
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "comments" and parts[3] == "status":
            try:
                comment_id = int(parts[2])
            except ValueError:
                self._send_json({"error": "Invalid comment_id"}, HTTPStatus.BAD_REQUEST)
                return
            self._handle_update_comment_status(comment_id, body)
            return

        # POST /api/drafts/<draft_id>/status
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "drafts" and parts[3] == "status":
            try:
                draft_id = int(parts[2])
            except ValueError:
                self._send_json({"error": "Invalid draft_id"}, HTTPStatus.BAD_REQUEST)
                return
            new_status = str(body.get("status", "")).strip()
            pub_url = str(body.get("published_url", "")).strip()
            raw_pub_aid = body.get("published_account_id")
            if raw_pub_aid is None:
                raw_pub_aid = body.get("account_id")
            pub_aid = str(raw_pub_aid).strip().lower() if raw_pub_aid is not None and str(raw_pub_aid).strip() else None
            try:
                with ProjectStore(self.cfg.db_path) as store:
                    updated = store.update_draft_status(
                        draft_id,
                        new_status,
                        published_url=pub_url,
                        published_account_id=pub_aid,
                    )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except KeyError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"draft": updated})
            return

        # POST /api/drafts/<draft_id>/open-for-publish
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "drafts"
            and parts[3] == "open-for-publish"
        ):
            try:
                draft_id = int(parts[2])
            except ValueError:
                self._send_json({"error": "Invalid draft_id"}, HTTPStatus.BAD_REQUEST)
                return
            self._handle_draft_open_for_publish(draft_id, body)
            return

        # POST /api/drafts/<draft_id>/safe-handoff (Zero-automation manual publish helper)
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "drafts"
            and parts[3] == "safe-handoff"
        ):
            try:
                draft_id = int(parts[2])
            except ValueError:
                self._send_json({"error": "Invalid draft_id"}, HTTPStatus.BAD_REQUEST)
                return
            self._handle_draft_safe_handoff(draft_id, body)
            return

        # POST /api/projects/<project_id>/drafts/<draft_id>/generate-media
        if (
            len(parts) == 6
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "drafts"
            and parts[5] == "generate-media"
        ):
            try:
                draft_id = int(parts[4])
            except ValueError:
                self._send_json({"error": "Invalid draft_id"}, HTTPStatus.BAD_REQUEST)
                return
            self._handle_draft_generate_media(urllib.parse.unquote(parts[2]), draft_id, body)
            return

        # POST /api/projects/<project_id>/drafts/<draft_id>/render-video
        if (
            len(parts) == 6
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "drafts"
            and parts[5] == "render-video"
        ):
            try:
                draft_id = int(parts[4])
            except ValueError:
                self._send_json({"error": "Invalid draft_id"}, HTTPStatus.BAD_REQUEST)
                return
            self._handle_draft_render_video(urllib.parse.unquote(parts[2]), draft_id, body)
            return

        # POST /api/projects/<project_id>/browser/open-unified
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "browser"
            and parts[4] == "open-unified"
        ):
            self._handle_open_unified_browser(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/comments/scan
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "comments"
            and parts[4] == "scan"
        ):
            self._handle_scan_comments(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/original/memory/summarize
        if (
            len(parts) == 6
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "original"
            and parts[4] == "memory"
            and parts[5] == "summarize"
        ):
            self._handle_original_memory_summarize(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/original/chat
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "original"
            and parts[4] == "chat"
        ):
            self._handle_original_chat(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/original/generate
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "original"
            and parts[4] == "generate"
        ):
            self._handle_original_generate(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/platforms/limits
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "platforms"
            and parts[4] == "limits"
        ):
            self._handle_update_platform_limits(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/platforms/<platform>/login
        if (
            len(parts) == 6
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "platforms"
            and parts[5] == "login"
        ):
            self._handle_platform_login(
                urllib.parse.unquote(parts[2]),
                urllib.parse.unquote(parts[4]),
                body,
            )
            return

        # POST /api/projects/<project_id>/hot-trends/refresh
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "hot-trends"
            and parts[4] == "refresh"
        ):
            self._handle_hot_trends_refresh(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/hot-trends/saved
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "hot-trends"
            and parts[4] == "saved"
        ):
            pid = urllib.parse.unquote(parts[2])
            try:
                with ProjectStore(self.cfg.db_path) as store:
                    saved = store.save_hot_trend(
                        pid,
                        title=str(body.get("title") or ""),
                        source=str(body.get("source") or ""),
                        url=str(body.get("url") or ""),
                        angle_suggestion=str(body.get("angle_suggestion") or ""),
                    )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"item": saved}, HTTPStatus.CREATED)
            return

        # POST /api/projects/<project_id>/hot-trends/generate
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "hot-trends"
            and parts[4] == "generate"
        ):
            self._handle_hot_trends_generate(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/benchmarks/accounts
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "benchmarks"
            and parts[4] == "accounts"
        ):
            pid = urllib.parse.unquote(parts[2])
            try:
                with ProjectStore(self.cfg.db_path) as store:
                    added = store.add_benchmark_account(pid, body)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except KeyError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"account": added}, HTTPStatus.CREATED)
            return

        # POST /api/projects/<project_id>/benchmarks/fetch
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "benchmarks"
            and parts[4] == "fetch"
        ):
            self._handle_benchmarks_fetch(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/benchmarks/import-url
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "benchmarks"
            and parts[4] == "import-url"
        ):
            self._handle_benchmarks_import_url(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/benchmarks/rewrite
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "benchmarks"
            and parts[4] == "rewrite"
        ):
            self._handle_benchmarks_rewrite(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/weekly/generate
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "weekly"
            and parts[4] == "generate"
        ):
            self._handle_weekly_generate(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/drafts/generate
        if (
            len(parts) == 5
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "drafts"
            and parts[4] == "generate"
        ):
            self._handle_drafts_generate(urllib.parse.unquote(parts[2]), body)
            return

        # POST /api/projects/<project_id>/writing-jobs/<job_id>/dismiss
        if (
            len(parts) == 6
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "writing-jobs"
            and parts[5] == "dismiss"
        ):
            pid = urllib.parse.unquote(parts[2])
            jid = urllib.parse.unquote(parts[4])
            ok = self.server.dismiss_writing_job(pid, jid)
            self._send_json({"ok": ok, "job_id": jid})
            return

        # POST /api/projects/<project_id>/push-drafts
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "push-drafts"
        ):
            self._handle_push_drafts(urllib.parse.unquote(parts[2]), body)
            return

        self._send_json({"error": f"Not found: {path}"}, HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------
    # DELETE routes
    # ------------------------------------------------------------------
    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        parts = [p for p in path.strip("/").split("/") if p]

        # DELETE /api/projects/<project_id>/hot-trends/saved/<trend_id> or ?id=<trend_id>
        if (
            len(parts) in (5, 6)
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "hot-trends"
            and parts[4] == "saved"
        ):
            raw_tid = parts[5] if len(parts) == 6 else (query.get("id") or [""])[0]
            try:
                trend_id = int(raw_tid)
            except ValueError:
                self._send_json({"error": "Invalid trend_id"}, HTTPStatus.BAD_REQUEST)
                return
            with ProjectStore(self.cfg.db_path) as store:
                deleted = store.delete_hot_trend(trend_id)
            if not deleted:
                self._send_json({"error": f"Saved trend not found: {trend_id}"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"deleted": True, "id": trend_id})
            return

        # DELETE /api/projects/<project_id>/accounts/<platform>/<account_id>
        if (
            len(parts) == 6
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "accounts"
        ):
            pid = urllib.parse.unquote(parts[2])
            plat = urllib.parse.unquote(parts[4])
            aid = urllib.parse.unquote(parts[5])
            self._handle_delete_project_account(pid, plat, aid)
            return

        # DELETE /api/projects/<project_id>/benchmarks/accounts/<account_id>
        if (
            len(parts) == 6
            and parts[0] == "api"
            and parts[1] == "projects"
            and parts[3] == "benchmarks"
            and parts[4] == "accounts"
        ):
            pid = urllib.parse.unquote(parts[2])
            acc_id = urllib.parse.unquote(parts[5])
            try:
                with ProjectStore(self.cfg.db_path) as store:
                    removed = store.remove_benchmark_account(pid, acc_id)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            if not removed:
                self._send_json({"error": f"Benchmark account not found: {acc_id}"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"deleted": True, "account_id": acc_id})
            return

        self._send_json({"error": f"Not found: {path}"}, HTTPStatus.NOT_FOUND)

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json({"error": f"Invalid JSON body: {exc}"}, HTTPStatus.BAD_REQUEST)
            return

        parts = [p for p in path.strip("/").split("/") if p]
        if path == "/api/schedule":
            self._handle_save_schedule(body)
            return

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "projects":
            self._handle_project_rename(urllib.parse.unquote(parts[2]), body)
            return

        # PUT /api/projects/<project_id>/backlog-cap
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "backlog-cap":
            self._handle_update_backlog_cap(urllib.parse.unquote(parts[2]), body)
            return

        self._send_json({"error": f"Not found: {path}"}, HTTPStatus.NOT_FOUND)

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json({"error": f"Invalid JSON body: {exc}"}, HTTPStatus.BAD_REQUEST)
            return

        parts = [p for p in path.strip("/").split("/") if p]
        if path == "/api/schedule":
            self._handle_save_schedule(body)
            return

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "projects":
            self._handle_project_rename(urllib.parse.unquote(parts[2]), body)
            return

        # PUT /api/projects/<project_id>/backlog-cap
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "backlog-cap":
            self._handle_update_backlog_cap(urllib.parse.unquote(parts[2]), body)
            return

        self._send_json({"error": f"Not found: {path}"}, HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------
    def _handle_get_schedule(self, *, dry_run: bool = False) -> None:
        cfg = self.cfg.read_schedule_config()
        eff_delay, summary_text = describe_schedule_config(cfg)
        win_status = query_windows_schedule_status(cfg["task_name"], dry_run=dry_run)
        self._send_json(
            {
                "ok": True,
                "config": cfg,
                "effective_random_delay_minutes": eff_delay,
                "summary_text": summary_text,
                "windows_task": win_status,
                "draft_only": DRAFT_ONLY,
            }
        )

    def _handle_save_schedule(self, body: dict[str, Any]) -> None:
        dry_run = bool(body.get("dry_run", False))
        existing = self.cfg.read_schedule_config()
        merged = dict(existing)
        for key in (
            "enabled",
            "mode",
            "window_start",
            "window_end",
            "interval_hours",
            "random_delay_minutes",
            "project_id",
            "platforms",
            "video_mode",
            "published_date_filter",
            "max_articles",
            "task_name",
        ):
            if key in body:
                merged[key] = body[key]
        try:
            saved = self.cfg.write_schedule_config(merged)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        eff_delay, summary_text = describe_schedule_config(saved)
        script_path = SCRIPT_DIR / "setup_daily_schedule.ps1"
        action = "install" if saved["enabled"] else "remove"
        cmd_args = build_schedule_ps_args(script_path, saved, action=action)
        synced = False
        sync_detail = "dry_run"
        if not dry_run and os.name == "nt" and script_path.is_file():
            try:
                proc = subprocess.run(
                    cmd_args,
                    cwd=str(self.cfg.repo_root),
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                synced = proc.returncode == 0
                sync_detail = (proc.stdout or proc.stderr or "").strip()[:400]
            except Exception as exc:
                synced = False
                sync_detail = str(exc)[:240]
        elif dry_run:
            synced = True

        win_status = query_windows_schedule_status(saved["task_name"], dry_run=dry_run)
        self._send_json(
            {
                "ok": True,
                "config": saved,
                "effective_random_delay_minutes": eff_delay,
                "summary_text": summary_text,
                "synced": synced,
                "sync_detail": sync_detail,
                "command_preview": cmd_args,
                "windows_task": win_status,
                "draft_only": DRAFT_ONLY,
            }
        )

    def _handle_run_schedule_now(self, body: dict[str, Any]) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if not self.cfg.read_switch():
            self._send_json(
                {"ok": False, "error": "总开关已软暂停 (0)，请先点右上角「恢复运行」后再试跑"},
                HTTPStatus.CONFLICT,
            )
            return
        dry_run = bool(body.get("dry_run", False))
        cfg = self.cfg.read_schedule_config()
        if body.get("project_id"):
            cfg["project_id"] = _sanitize_sched_token(body.get("project_id"), cfg["project_id"])
        script_path = SCRIPT_DIR / "setup_daily_schedule.ps1"
        cmd_args = build_schedule_ps_args(script_path, cfg, action="run-now", skip_window_check=True)
        launched = False
        if not dry_run and os.name == "nt" and script_path.is_file():
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen(
                    cmd_args,
                    cwd=str(self.cfg.repo_root),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                launched = True
            except Exception as exc:
                self._send_json({"ok": False, "error": f"启动试跑失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
        self._send_json(
            {
                "ok": True,
                "launched": launched,
                "dry_run": dry_run,
                "skipped_window_check": True,
                "command_preview": cmd_args,
                "draft_only": DRAFT_ONLY,
            }
        )

    def _gateway_config_snapshot(self) -> dict[str, Any]:
        env_map = _read_env_file_map(self.cfg.repo_root / ".env")
        gw_url = (os.environ.get("SG_GATEWAY_URL") or env_map.get("SG_GATEWAY_URL") or "").strip()
        gw_token = (os.environ.get("SG_GATEWAY_TOKEN") or env_map.get("SG_GATEWAY_TOKEN") or "").strip()
        topup_url = (
            os.environ.get("SG_PORTAL_TOPUP_URL") or env_map.get("SG_PORTAL_TOPUP_URL") or ""
        ).strip()
        token_masked = mask_secret_token(gw_token)
        configured = bool(token_masked and gw_url.lower().startswith(("http://", "https://")))
        clean_base = gw_url.rstrip("/")
        root_base = clean_base[:-3] if clean_base.lower().endswith("/v1") else clean_base
        return {
            "gw_url": gw_url,
            "gw_token": gw_token,
            "topup_url": topup_url,
            "token_masked": token_masked,
            "configured": configured,
            "root_base": root_base,
        }

    def _proxy_gateway_json(
        self,
        snap: dict[str, Any],
        method: str,
        endpoint_path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{snap['root_base']}{endpoint_path}"
        headers = {
            "Authorization": f"Bearer {snap['gw_token']}",
            "Accept": "application/json",
        }
        data_bytes: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                parsed = {"data": parsed}
            return status, parsed
        except urllib.error.HTTPError as exc:
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_err = ""
            try:
                parsed_err = json.loads(raw_err) if raw_err.strip() else {}
                if not isinstance(parsed_err, dict):
                    parsed_err = {"error": raw_err or str(exc.reason)}
            except ValueError:
                parsed_err = {"error": raw_err or str(exc.reason)}
            return int(exc.code), parsed_err
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return int(HTTPStatus.BAD_GATEWAY), {"ok": False, "error": f"连接统一网关失败: {exc}"}

    @classmethod
    def _strip_token_leak(cls, obj: Any, secret: str) -> Any:
        if not secret:
            return obj
        if isinstance(obj, str):
            return obj.replace(secret, mask_secret_token(secret) or "****")
        if isinstance(obj, dict):
            return {k: cls._strip_token_leak(v, secret) for k, v in obj.items()}
        if isinstance(obj, list):
            return [cls._strip_token_leak(v, secret) for v in obj]
        return obj

    def _handle_get_gateway_plans(self, *, dry_run: bool = False) -> None:
        snap = self._gateway_config_snapshot()
        if not snap["configured"]:
            self._send_json(
                {
                    "ok": True,
                    "configured": False,
                    "plans": [],
                    "trial_eligible": False,
                    "balance": 0,
                    "topup_url": snap["topup_url"],
                },
                HTTPStatus.OK,
            )
            return

        if dry_run:
            def _prices_map(monthly_pts: int) -> dict[str, int]:
                return {
                    str(m): int(compute_discounted_plan_points(monthly_pts, m)["final_points"])
                    for m in (1, 3, 6, 12)
                }

            self._send_json(
                {
                    "ok": True,
                    "configured": True,
                    "dry_run": True,
                    "trial_eligible": True,
                    "balance": 200,
                    "currency": "点",
                    "topup_url": snap["topup_url"] or snap["gw_url"],
                    "token_masked": snap["token_masked"],
                    "duration_discounts": dict(DEFAULT_DURATION_DISCOUNTS),
                    "plans": [
                        {
                            "plan_code": "creator",
                            "plan_name": "个人创作者版",
                            "points_per_month": 59,
                            "prices_by_months": _prices_map(59),
                            "max_account_slots": 4,
                            "allow_global_platforms": False,
                            "monthly_chat_quota": 600,
                            "monthly_image_quota": 150,
                            "recommended": False,
                        },
                        {
                            "plan_code": "matrix",
                            "plan_name": "矩阵出海版",
                            "points_per_month": 169,
                            "prices_by_months": _prices_map(169),
                            "max_account_slots": 12,
                            "allow_global_platforms": True,
                            "monthly_chat_quota": 2000,
                            "monthly_image_quota": 500,
                            "recommended": True,
                        },
                        {
                            "plan_code": "flagship",
                            "plan_name": "工作室旗舰版",
                            "points_per_month": 399,
                            "prices_by_months": _prices_map(399),
                            "max_account_slots": 40,
                            "allow_global_platforms": True,
                            "monthly_chat_quota": 6000,
                            "monthly_image_quota": 1500,
                            "recommended": False,
                        },
                    ],
                },
                HTTPStatus.OK,
            )
            return

        status, upstream = self._proxy_gateway_json(snap, "GET", "/api/v1/plans")
        safe_up = self._strip_token_leak(upstream, snap["gw_token"])
        if 200 <= status < 300 and isinstance(safe_up, dict) and "allow_global_platforms" in safe_up:
            self.server.gateway_allow_global_platforms = bool(safe_up.get("allow_global_platforms", False))
        merged = {
            "ok": 200 <= status < 300,
            **safe_up,
            "configured": True,
            "topup_url": snap["topup_url"] or str(safe_up.get("topup_url") or "").strip() or snap["gw_url"],
            "token_masked": snap["token_masked"],
        }
        self._send_json(merged, status)

    def _handle_gateway_claim_trial(self, body: dict[str, Any]) -> None:
        snap = self._gateway_config_snapshot()
        if not snap["configured"]:
            self._send_json(
                {"error": "请先在「👤 我的账号」保存并激活统一网关授权码"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        if body.get("dry_run") is True:
            self._send_json(
                {
                    "ok": True,
                    "dry_run": True,
                    "plan": "trial",
                    "plan_name": "体验版",
                    "max_account_slots": 2,
                    "expires_at": "2027-01-05",
                    "token_masked": snap["token_masked"],
                    "message": "离线演练：已免费领取 7 天体验版（2 个账号席位）",
                },
                HTTPStatus.OK,
            )
            return

        status, upstream = self._proxy_gateway_json(snap, "POST", "/api/v1/claim-trial", payload={})
        safe_up = self._strip_token_leak(upstream, snap["gw_token"])
        if 200 <= status < 300 and isinstance(safe_up, dict) and "allow_global_platforms" in safe_up:
            self.server.gateway_allow_global_platforms = bool(safe_up.get("allow_global_platforms", False))
        merged = {
            "ok": 200 <= status < 300,
            **safe_up,
            "token_masked": snap["token_masked"],
        }
        self._send_json(merged, status)

    def _handle_gateway_subscribe(self, body: dict[str, Any]) -> None:
        snap = self._gateway_config_snapshot()
        if not snap["configured"]:
            self._send_json(
                {"error": "请先在「👤 我的账号」保存并激活统一网关授权码"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        plan_code = str(body.get("plan_code") or "").strip()
        if not plan_code:
            self._send_json({"error": "请选择要开通的套餐档位（plan_code 不能为空）"}, HTTPStatus.BAD_REQUEST)
            return
        raw_months = body.get("months", 1)
        if isinstance(raw_months, bool):
            self._send_json({"error": "months 必须为 1 / 3 / 6 / 12"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            months = int(raw_months)
        except (TypeError, ValueError):
            self._send_json({"error": "months 必须为 1 / 3 / 6 / 12"}, HTTPStatus.BAD_REQUEST)
            return
        if months not in (1, 3, 6, 12):
            self._send_json({"error": "开通时长仅支持 1 / 3 / 6 / 12 个月"}, HTTPStatus.BAD_REQUEST)
            return

        if body.get("dry_run") is True:
            self._send_json(
                {
                    "ok": True,
                    "dry_run": True,
                    "plan_code": plan_code,
                    "months": months,
                    "token_masked": snap["token_masked"],
                    "message": f"离线演练：已用积分兑换 {plan_code}（{months} 个月）",
                },
                HTTPStatus.OK,
            )
            return

        status, upstream = self._proxy_gateway_json(
            snap,
            "POST",
            "/api/v1/subscribe",
            payload={"plan_code": plan_code, "months": months},
        )
        safe_up = self._strip_token_leak(upstream, snap["gw_token"])
        effective_topup = (
            str(safe_up.get("topup_url") or "").strip()
            or snap["topup_url"]
            or snap["gw_url"]
        )
        if status == 402:
            self._send_json(
                {
                    **safe_up,
                    "ok": False,
                    "code": str(safe_up.get("code") or "INSUFFICIENT_POINTS"),
                    "shortfall": safe_up.get("shortfall"),
                    "topup_url": effective_topup,
                    "token_masked": snap["token_masked"],
                    "error": str(
                        safe_up.get("error") or safe_up.get("message") or "官网积分不足，请先前往官网充值"
                    ),
                },
                402,
            )
            return
        merged = {
            "ok": 200 <= status < 300,
            **safe_up,
            "topup_url": effective_topup,
            "token_masked": snap["token_masked"],
        }
        if 200 <= status < 300 and isinstance(safe_up, dict) and "allow_global_platforms" in safe_up:
            self.server.gateway_allow_global_platforms = bool(safe_up.get("allow_global_platforms", False))
        self._send_json(merged, status)

    def _handle_get_gateway_config(self) -> None:
        env_map = _read_env_file_map(self.cfg.repo_root / ".env")
        gw_url = (os.environ.get("SG_GATEWAY_URL") or env_map.get("SG_GATEWAY_URL") or "").strip()
        gw_token = (os.environ.get("SG_GATEWAY_TOKEN") or env_map.get("SG_GATEWAY_TOKEN") or "").strip()
        topup_url = (
            os.environ.get("SG_PORTAL_TOPUP_URL") or env_map.get("SG_PORTAL_TOPUP_URL") or ""
        ).strip()
        token_masked = mask_secret_token(gw_token)
        configured = bool(token_masked and gw_url.lower().startswith(("http://", "https://")))
        self._send_json(
            {
                "ok": True,
                "configured": configured,
                "gateway_url": gw_url,
                "topup_url": topup_url,
                "token_masked": token_masked,
                "account_url": DEFAULT_PETENNA_ACCOUNT_URL,
                "default_gateway_url": DEFAULT_PETENNA_GATEWAY_URL,
                "default_topup_url": DEFAULT_PETENNA_TOPUP_URL,
            },
            HTTPStatus.OK,
        )

    def _handle_get_gateway_balance(self, *, dry_run: bool = False) -> None:
        env_map = _read_env_file_map(self.cfg.repo_root / ".env")
        gw_url = (os.environ.get("SG_GATEWAY_URL") or env_map.get("SG_GATEWAY_URL") or "").strip()
        gw_token = (os.environ.get("SG_GATEWAY_TOKEN") or env_map.get("SG_GATEWAY_TOKEN") or "").strip()
        topup_url = (
            os.environ.get("SG_PORTAL_TOPUP_URL") or env_map.get("SG_PORTAL_TOPUP_URL") or ""
        ).strip()
        token_masked = mask_secret_token(gw_token)
        configured = bool(token_masked and gw_url.lower().startswith(("http://", "https://")))
        if not configured:
            self.server.gateway_allow_global_platforms = None
            self._send_json(
                {
                    "ok": True,
                    "configured": False,
                    "remaining": None,
                    "currency": "¥",
                    "balance_display": "",
                    "low_balance": False,
                    "topup_url": topup_url,
                    "token_masked": "",
                },
                HTTPStatus.OK,
            )
            return

        if dry_run:
            self.server.gateway_allow_global_platforms = True
            self._send_json(
                {
                    "ok": True,
                    "configured": True,
                    "dry_run": True,
                    "remaining": 22.0,
                    "balance": 22.0,
                    "currency": "点",
                    "plan": "pro_matrix",
                    "plan_name": "矩阵出海版",
                    "expires_at": "2027-01-28",
                    "max_account_slots": 12,
                    "allow_global_platforms": True,
                    "monthly_chat_quota": 2000,
                    "monthly_chat_used": 128,
                    "monthly_image_quota": 500,
                    "monthly_image_used": 42,
                    "balance_display": "👑 矩阵出海版 · 配图 42/500 · 积分 22",
                    "low_balance": False,
                    "topup_url": topup_url or gw_url,
                    "token_masked": token_masked,
                    "source": "dry_run",
                    "error": "",
                },
                HTTPStatus.OK,
            )
            return

        bal = fetch_gateway_balance(gw_url, gw_token)
        if bal.get("ok") and "allow_global_platforms" in bal:
            self.server.gateway_allow_global_platforms = bool(bal.get("allow_global_platforms", False))
        effective_topup = topup_url or str(bal.get("topup_url") or "").strip() or gw_url
        self._send_json(
            {
                "ok": bool(bal.get("ok")),
                "configured": True,
                "remaining": bal.get("remaining"),
                "balance": bal.get("remaining"),
                "currency": str(bal.get("currency") or "¥"),
                "plan": str(bal.get("plan") or ""),
                "plan_name": str(bal.get("plan_name") or ""),
                "expires_at": str(bal.get("expires_at") or ""),
                "max_account_slots": bal.get("max_account_slots"),
                "allow_global_platforms": bool(bal.get("allow_global_platforms", False)),
                "monthly_chat_quota": bal.get("monthly_chat_quota"),
                "monthly_chat_used": bal.get("monthly_chat_used"),
                "monthly_image_quota": bal.get("monthly_image_quota"),
                "monthly_image_used": bal.get("monthly_image_used"),
                "balance_display": str(bal.get("balance_display") or ""),
                "low_balance": bool(bal.get("low_balance", False)),
                "topup_url": effective_topup,
                "token_masked": token_masked,
                "username": str(bal.get("username") or ""),
                "mobile_masked": str(bal.get("mobile_masked") or ""),
                "source": str(bal.get("source") or ""),
                "error": str(bal.get("error") or ""),
            },
            HTTPStatus.OK,
        )

    def _handle_set_gateway_config(self, body: dict[str, Any]) -> None:
        raw_url = str(body.get("gateway_url") or "")
        raw_token = str(body.get("gateway_token") or "")
        has_topup = "topup_url" in body
        raw_topup = str(body.get("topup_url") or "") if has_topup else ""
        if (
            any(ch in raw_url for ch in ("\r", "\n"))
            or any(ch in raw_token for ch in ("\r", "\n"))
            or any(ch in raw_topup for ch in ("\r", "\n"))
        ):
            self._send_json(
                {"error": "网关地址、充值链接与授权码不能包含换行符"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        gw_url = raw_url.strip() or DEFAULT_PETENNA_GATEWAY_URL
        gw_token = raw_token.strip()
        topup_url = raw_topup.strip()
        if not topup_url and gw_url == DEFAULT_PETENNA_GATEWAY_URL:
            topup_url = DEFAULT_PETENNA_TOPUP_URL
            has_topup = True
        parsed = urllib.parse.urlparse(gw_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or any(c.isspace() for c in gw_url):
            self._send_json(
                {"error": "网关地址必须以 http:// 或 https:// 开头且为有效地址"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if topup_url:
            p_top = urllib.parse.urlparse(topup_url)
            if p_top.scheme.lower() not in ("http", "https") or not p_top.netloc or any(c.isspace() for c in topup_url):
                self._send_json(
                    {"error": "官网充值地址必须以 http:// 或 https:// 开头且为有效地址"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
        if not gw_token or gw_token.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")):
            self._send_json(
                {"error": "请输入管理员发放的有效专属授权码"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        updates: dict[str, str] = {
            "SG_GATEWAY_URL": gw_url,
            "SG_GATEWAY_TOKEN": gw_token,
        }
        if has_topup:
            updates["SG_PORTAL_TOPUP_URL"] = topup_url

        env_path = self.cfg.repo_root / ".env"
        try:
            _upsert_env_vars(env_path, updates)
        except OSError as exc:
            self._send_json({"error": f"写入本地 .env 失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        os.environ["SG_GATEWAY_URL"] = gw_url
        self.server.gateway_allow_global_platforms = None
        os.environ["SG_GATEWAY_TOKEN"] = gw_token
        if has_topup:
            os.environ["SG_PORTAL_TOPUP_URL"] = topup_url
        effective_topup = (
            topup_url
            if has_topup
            else (
                os.environ.get("SG_PORTAL_TOPUP_URL")
                or _read_env_file_map(env_path).get("SG_PORTAL_TOPUP_URL")
                or ""
            ).strip()
        )
        self._send_json(
            {
                "ok": True,
                "configured": True,
                "gateway_url": gw_url,
                "topup_url": effective_topup,
                "token_masked": mask_secret_token(gw_token),
            },
            HTTPStatus.OK,
        )

    def _resolve_wecom_webhook_url(self) -> str:
        env_map = _read_env_file_map(self.cfg.repo_root / ".env")
        return (os.environ.get("WECOM_WEBHOOK_URL") or env_map.get("WECOM_WEBHOOK_URL") or "").strip()

    def _handle_get_wecom_webhook(self) -> None:
        raw_url = self._resolve_wecom_webhook_url()
        masked = _mask_webhook_url(raw_url)
        self._send_json(
            {
                "ok": True,
                "configured": bool(masked),
                "webhook_masked": masked,
            },
            HTTPStatus.OK,
        )

    def _handle_set_wecom_webhook(self, body: dict[str, Any]) -> None:
        env_path = self.cfg.repo_root / ".env"
        should_clear = bool(body.get("clear", False))
        raw_url = str(body.get("webhook_url") or "")
        if should_clear or raw_url == "":
            try:
                _upsert_env_vars(env_path, {"WECOM_WEBHOOK_URL": ""})
            except OSError as exc:
                self._send_json({"error": f"写入本地 .env 失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            os.environ["WECOM_WEBHOOK_URL"] = ""
            self._send_json(
                {"ok": True, "configured": False, "webhook_masked": ""},
                HTTPStatus.OK,
            )
            return

        if any(ch in raw_url for ch in ("\r", "\n")):
            self._send_json({"error": "Webhook 地址不能包含换行符"}, HTTPStatus.BAD_REQUEST)
            return
        clean_url = raw_url.strip()
        parsed = urllib.parse.urlparse(clean_url)
        if (
            parsed.scheme.lower() not in ("http", "https")
            or not parsed.netloc
            or any(c.isspace() for c in clean_url)
            or "REPLACE_WITH" in clean_url
        ):
            self._send_json(
                {"error": "企业微信 Webhook 地址必须以 http:// 或 https:// 开头且为有效地址"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        try:
            _upsert_env_vars(env_path, {"WECOM_WEBHOOK_URL": clean_url})
        except OSError as exc:
            self._send_json({"error": f"写入本地 .env 失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        os.environ["WECOM_WEBHOOK_URL"] = clean_url
        self._send_json(
            {
                "ok": True,
                "configured": True,
                "webhook_masked": _mask_webhook_url(clean_url),
            },
            HTTPStatus.OK,
        )

    def _handle_test_wecom_webhook(self, body: dict[str, Any]) -> None:
        raw_url = self._resolve_wecom_webhook_url()
        masked = _mask_webhook_url(raw_url)
        if not masked:
            self._send_json(
                {"error": "请先保存企业微信机器人 Webhook 地址"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        if body.get("dry_run") is True:
            self._send_json(
                {
                    "ok": True,
                    "dry_run": True,
                    "sent": False,
                    "webhook_masked": masked,
                    "message": "离线演练：Webhook 格式已就绪",
                },
                HTTPStatus.OK,
            )
            return

        payload = json.dumps(
            {
                "msgtype": "markdown",
                "markdown": {
                    "content": (
                        "## 🔔 Petenna AI 增长工作台通知测试\n"
                        "> 你的企业微信机器人已连通！后续日报、草稿箱验收单与高意向评论将自动推送至此群。"
                    )
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            raw_url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp_body = json.loads(resp.read().decode("utf-8", errors="replace"))
            errcode = int(resp_body.get("errcode", -1))
            if errcode == 0:
                self._send_json(
                    {
                        "ok": True,
                        "sent": True,
                        "webhook_masked": masked,
                        "message": "✅ 测试消息已发送至你的企业微信群，请查看手机确认！",
                    },
                    HTTPStatus.OK,
                )
                return
            errmsg = str(resp_body.get("errmsg") or f"errcode={errcode}")
            self._send_json(
                {
                    "ok": False,
                    "sent": False,
                    "webhook_masked": masked,
                    "error": f"企业微信返回错误：{errmsg}",
                },
                HTTPStatus.BAD_GATEWAY,
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self._send_json(
                {
                    "ok": False,
                    "sent": False,
                    "webhook_masked": masked,
                    "error": f"发送测试消息失败：{exc}",
                },
                HTTPStatus.BAD_GATEWAY,
            )

    def _handle_project_rename(self, project_id: str, body: dict[str, Any]) -> None:
        has_name = "name" in body
        has_group = "account_group" in body
        has_brief = "product_brief" in body
        if not (has_name or has_group or has_brief):
            self._send_json({"error": "Missing required field: name"}, HTTPStatus.BAD_REQUEST)
            return
        name_val = str(body.get("name", "")).strip() if has_name else None
        if has_name and not name_val:
            self._send_json({"error": "Project name cannot be empty"}, HTTPStatus.BAD_REQUEST)
            return
        group_val = str(body.get("account_group", "")).strip() if has_group else None
        brief_val = body.get("product_brief") if has_brief else None
        if has_brief and brief_val is not None and not isinstance(brief_val, dict):
            self._send_json({"error": "product_brief must be a JSON object"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            with ProjectStore(self.cfg.db_path) as store:
                merged_brief = None
                if has_brief:
                    existing = store.get_project(project_id)
                    if existing is None:
                        self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                        return
                    merged_brief = _normalize_product_brief_update(
                        existing.get("product_brief") if isinstance(existing.get("product_brief"), dict) else {},
                        brief_val if isinstance(brief_val, dict) else {},
                    )
                updated = store.update_project(
                    project_id,
                    name=name_val,
                    account_group=group_val,
                    product_brief=merged_brief if has_brief else None,
                )
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if updated is None:
            self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json({"ok": True, "project": updated})

    def _handle_project_overview(self, project_id: str) -> None:
        today_str = dt.date.today().isoformat()
        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            platforms = store.list_project_platforms(project_id, profile_root=self.cfg.profile_root)
            drafts = store.list_drafts(project_id, limit=200)
            drafts.sort(
                key=lambda d: (
                    str(d.get("updated_at") or d.get("created_at") or ""),
                    int(d.get("id") or 0),
                ),
                reverse=True,
            )
            saved_trends = store.list_saved_hot_trends(project_id)
            gen_hot_urls, gen_hot_titles = self._collect_generated_hot_trend_keys(store, project_id)
            gen_bm_urls, gen_bm_titles = self._collect_generated_benchmark_keys(store, project_id)
            gen_weekly_map = self._collect_generated_weekly_topic_ids(store, project_id)
            gen_orig_map = self._collect_generated_original_fingerprints(store, project_id)
            daily_limits = store.get_daily_publish_limits(project_id)
            today_pushed_counts = store.count_today_pushed_by_platform(project_id, today_str=today_str)
            pending_backlog_cap = store.get_pending_backlog_cap(project_id)
            pending_topic_count = store.count_pending_draft_topics(project_id)
            backlog_paused = pending_backlog_cap > 0 and pending_topic_count >= pending_backlog_cap

            benchmarks: list[dict[str, Any]] = []
            for acc in project.get("benchmark_accounts") or []:
                acc_id = str(acc.get("id") or acc.get("name") or "bench")
                limit = int(acc.get("daily_history_limit", 10))
                stats = store.get_benchmark_stats(
                    project_id, acc_id, today_str, daily_history_limit=limit
                )
                benchmarks.append({**acc, "stats": stats})

        status_counts = {st: 0 for st in DRAFT_STATUSES}
        saved_trend_titles = [
            str(t.get("title") or "").strip()
            for t in saved_trends
            if str(t.get("title") or "").strip()
        ]
        with self.server.generating_lock:
            generating_snapshot = set(self.server.generating_draft_ids)
            queued_list_snapshot = list(self.server.queued_draft_ids)
            running_snapshot = set(self.server.running_draft_ids)
            errors_snapshot = dict(self.server.generating_errors)
        queue_pos_map = {did: idx for idx, did in enumerate(queued_list_snapshot, start=1)}
        for d in drafts:
            st = d.get("status", "")
            if st in status_counts:
                status_counts[st] += 1
            suggested: list[str] = []
            ddir = str(d.get("draft_dir") or "").strip()
            if ddir:
                for rel_meta in ("meta.json", "wechat/meta.json"):
                    mpath = Path(ddir) / rel_meta
                    if mpath.is_file():
                        try:
                            mobj = json.loads(mpath.read_text(encoding="utf-8"))
                            raw_tags = mobj.get("suggested_trending_hashtags")
                            if isinstance(raw_tags, list) and raw_tags:
                                suggested = [str(x).strip() for x in raw_tags if str(x).strip()][:2]
                                break
                        except (OSError, ValueError):
                            pass
            if not suggested:
                suggested = match_trending_hashtags(
                    str(d.get("title") or ""),
                    "",
                    hot_trends=saved_trend_titles,
                    limit=2,
                )
            d["suggested_hashtags"] = suggested
            d["media_ready"] = self._is_draft_media_ready(str(d.get("platform") or ""), ddir)
            en_mp4_path = Path(ddir) / "video" / "short_video_en.mp4" if ddir else None
            d["has_english_video"] = bool(
                en_mp4_path and en_mp4_path.is_file() and en_mp4_path.stat().st_size > 0
            )
            did = int(d.get("id") or 0)
            d["media_generating"] = did in generating_snapshot
            d["media_queued"] = did in queue_pos_map
            d["media_queue_position"] = queue_pos_map.get(did, 0)
            d["media_error"] = str(errors_snapshot.get(did) or "")

        weekly_path = self.cfg.drafts_root / project_id / "weekly_topics.json"
        weekly_topics: dict[str, Any] = {"topics": [], "bucket_plan": {}, "generated_at": ""}
        if weekly_path.is_file():
            try:
                weekly_topics = json.loads(weekly_path.read_text(encoding="utf-8"))
            except ValueError:
                pass
        if isinstance(weekly_topics, dict):
            weekly_topics["generated_topic_ids"] = sorted(gen_weekly_map.keys())

        hot_drafts = [d for d in drafts if d.get("source_type") == "hot_trend"]
        proj_port = resolve_project_cdp_port(project_id)
        proj_cdp_url = resolve_project_cdp_url(project_id)
        live = probe_unified_browser_login_states(project_id=project_id, timeout_s=1.0)
        live_map = live.get("platforms") or {}
        browser_running = bool(live.get("browser_running", False))
        for p_item in platforms:
            plat_key = str(p_item.get("platform") or "").strip().lower()
            info = live_map.get(plat_key) or {
                "state": "browser_closed" if not browser_running else "tab_missing",
                "logged_in": False,
                "label": "浏览器未启动" if not browser_running else "未打开标签",
                "tab_url": "",
                "tab_title": "",
            }
            p_item["live_state"] = info["state"]
            p_item["live_label"] = info["label"]
            p_item["tab_url"] = info.get("tab_url", "")
            p_item["browser_running"] = browser_running
            p_item["logged_in"] = bool(info.get("logged_in", False)) if browser_running else False

        platform_accounts = self._build_enriched_platform_accounts(
            project_id,
            default_live=live,
            probe_matrix=True,
        )

        brief_obj = project.get("product_brief") if isinstance(project.get("product_brief"), dict) else {}
        env_map_ov = _read_env_file_map(self.cfg.repo_root / ".env")
        gw_url_ov = (os.environ.get("SG_GATEWAY_URL") or env_map_ov.get("SG_GATEWAY_URL") or "").strip()
        gw_tok_ov = (os.environ.get("SG_GATEWAY_TOKEN") or env_map_ov.get("SG_GATEWAY_TOKEN") or "").strip()
        gw_configured_ov = bool(mask_secret_token(gw_tok_ov) and gw_url_ov.lower().startswith(("http://", "https://")))
        has_intro_ov = bool(
            str(brief_obj.get("intro") or "").strip()
            or str(brief_obj.get("positioning") or "").strip()
        )
        onboarding_info = {
            "needs_setup": (not gw_configured_ov) or (not has_intro_ov),
            "gateway_configured": gw_configured_ov,
            "has_project_intro": has_intro_ov,
            "onboarding_completed": bool(brief_obj.get("onboarding_completed", False)),
            "is_default_template": project_id in ("my_brand", "petenna") and not has_intro_ov,
            "version": CLIENT_VERSION,
        }

        self._send_json(
            {
                "project": project,
                "draft_only": DRAFT_ONLY,
                "client_version": CLIENT_VERSION,
                "onboarding": onboarding_info,
                "switch_enabled": self.cfg.read_switch(),
                "cdp_port": proj_port,
                "cdp_url": proj_cdp_url,
                "browser_running": browser_running,
                "expired_platforms": list(live.get("expired_platforms") or []),
                "online_count": int(live.get("online_count") or 0),
                "checked_at": live.get("checked_at", ""),
                "platforms": platforms,
                "platform_accounts": platform_accounts,
                "daily_limits": daily_limits,
                "today_pushed_counts": today_pushed_counts,
                "pending_backlog_cap": pending_backlog_cap,
                "pending_topic_count": pending_topic_count,
                "backlog_paused": backlog_paused,
                "hot_trends": {
                    "items": DEFAULT_MOCK_HOT_TRENDS,
                    "saved": saved_trends,
                    "drafts": hot_drafts,
                    "generated_keys": {
                        "urls": sorted(gen_hot_urls),
                        "titles": sorted(gen_hot_titles),
                    },
                },
                "benchmarks": benchmarks,
                "benchmarks_generated_keys": {
                    "urls": sorted(gen_bm_urls),
                    "titles": sorted(gen_bm_titles),
                },
                "original_generated_fps": sorted(gen_orig_map.keys()),
                "drafts": drafts,
                "safe_manual_platforms": sorted(SAFE_MANUAL_DEFAULT_PLATFORMS),
                "media_queue": {
                    "running": len(running_snapshot),
                    "queued": len(queued_list_snapshot),
                    "max_concurrent_media": MAX_CONCURRENT_MEDIA_JOBS,
                    "max_concurrent_video": MAX_CONCURRENT_VIDEO_JOBS,
                },
                "status_counts": status_counts,
                "draft_statuses": list(DRAFT_STATUSES),
                "weekly_topics": weekly_topics,
                "writing_jobs": self.server.list_writing_jobs(project_id),
            }
        )

    def _handle_update_backlog_cap(self, project_id: str, body: dict[str, Any]) -> None:
        raw_cap = body.get("pending_backlog_cap")
        if raw_cap is None or isinstance(raw_cap, bool) or not isinstance(raw_cap, int):
            self._send_json(
                {"error": "pending_backlog_cap must be an integer between 0 and 100"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            with ProjectStore(self.cfg.db_path) as store:
                if not store.get_project(project_id):
                    self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                    return
                saved = store.update_pending_backlog_cap(project_id, raw_cap)
                cnt = store.count_pending_draft_topics(project_id)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json(
            {
                "ok": True,
                "pending_backlog_cap": saved,
                "pending_topic_count": cnt,
                "backlog_paused": saved > 0 and cnt >= saved,
            }
        )

    def _handle_archive_stale_drafts(self, project_id: str, body: dict[str, Any]) -> None:
        raw_days = body.get("older_than_days", 7)
        if isinstance(raw_days, bool) or not isinstance(raw_days, int):
            self._send_json(
                {"error": "older_than_days must be an integer between 1 and 365"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            with ProjectStore(self.cfg.db_path) as store:
                if not store.get_project(project_id):
                    self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                    return
                res = store.archive_stale_pending_drafts(project_id, older_than_days=raw_days)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "project_id": project_id,
                **res,
            }
        )

    def _handle_open_unified_browser(self, project_id: str, body: dict[str, Any]) -> None:
        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return

        dry_run = bool(body.get("dry_run", False))
        raw_port = body.get("port")
        try:
            port = int(raw_port) if raw_port is not None else resolve_project_cdp_port(project_id)
            profile_dir = get_unified_profile_dir(project_id, profile_root=self.cfg.profile_root)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if dry_run:
            self._send_json(
                {
                    "ok": True,
                    "dry_run": True,
                    "draft_only": DRAFT_ONLY,
                    "project_id": project_id,
                    "cdp_port": port,
                    "cdp_url": f"http://127.0.0.1:{port}",
                    "profile_dir": str(profile_dir),
                    "tabs": PLATFORM_TAB_URLS,
                },
                HTTPStatus.OK,
            )
            return

        res = ensure_unified_browser(
            project_id,
            profile_root=self.cfg.profile_root,
            port=port,
        )
        status = HTTPStatus.OK if res.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR
        self._send_json(
            {
                **res,
                "cdp_port": int(res.get("cdp_port") or port),
                "cdp_url": str(res.get("cdp_url") or f"http://127.0.0.1:{port}"),
                "draft_only": DRAFT_ONLY,
                "project_id": project_id,
                "tabs": PLATFORM_TAB_URLS,
            },
            status,
        )

    def _handle_list_comments(
        self,
        project_id: str,
        *,
        status: str = "pending",
        platform: str = "all",
        intent: str = "all",
    ) -> None:
        plat_filter = str(platform or "all").strip().lower() or "all"
        intent_filter = str(intent or "all").strip().lower() or "all"
        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            status_items = store.list_comment_records(project_id, status=status, platform="all", limit=500)
            pending_items = (
                status_items
                if status == "pending"
                else store.list_comment_records(project_id, status="pending", platform="all", limit=500)
            )

        platform_counts: dict[str, int] = {}
        for c in status_items:
            p_key = str(c.get("platform") or "").strip().lower()
            if p_key:
                platform_counts[p_key] = platform_counts.get(p_key, 0) + 1

        filtered: list[dict[str, Any]] = []
        for c in status_items:
            c_plat = str(c.get("platform") or "").strip().lower()
            c_intent = str(c.get("intent") or "normal").strip().lower()
            if plat_filter == "domestic" and c_plat not in DOMESTIC_COMMENT_PLATFORMS:
                continue
            if plat_filter == "global" and c_plat not in GLOBAL_COMMENT_PLATFORMS:
                continue
            if plat_filter not in ("all", "domestic", "global") and c_plat != plat_filter:
                continue
            if intent_filter in ("high", "normal", "negative") and c_intent != intent_filter:
                continue
            filtered.append(c)

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "project_id": project_id,
                "pending_count": len(pending_items),
                "high_intent_count": sum(1 for c in pending_items if c.get("intent") == "high"),
                "platform_counts": platform_counts,
                "comments": filtered[:100],
            },
            HTTPStatus.OK,
        )

    def _handle_scan_comments(self, project_id: str, body: dict[str, Any]) -> None:
        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
        dry_run = bool(body.get("dry_run", False))
        notify_wecom = bool(body.get("notify_wecom", True))
        raw_platforms = body.get("platforms")
        platforms_filter: list[str] | None = None
        if isinstance(raw_platforms, list):
            cleaned = [str(p).strip().lower() for p in raw_platforms if str(p).strip()]
            if cleaned and "all" not in cleaned:
                platforms_filter = cleaned
        elif isinstance(raw_platforms, str):
            cleaned_str = raw_platforms.strip().lower()
            if cleaned_str and cleaned_str != "all":
                platforms_filter = [cleaned_str]
        res = run_comment_scan(
            project_id=project_id,
            db_path=self.cfg.db_path,
            dry_run=dry_run,
            notify_wecom=notify_wecom,
            platforms=platforms_filter,
        )
        self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_update_comment_status(self, comment_id: int, body: dict[str, Any]) -> None:
        new_status = str(body.get("status") or "").strip().lower()
        try:
            with ProjectStore(self.cfg.db_path) as store:
                updated = store.update_comment_status(comment_id, new_status)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if not updated:
            self._send_json({"error": f"Comment not found: {comment_id}"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json({"ok": True, "comment": updated}, HTTPStatus.OK)

    def _handle_original_memory(self, project_id: str) -> None:
        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            sessions = store.list_chat_sessions(project_id, limit=10)
            latest = sessions[0] if sessions else None
            profile = store.get_user_strategy_profile(project_id)
        self._send_json(
            {
                "ok": True,
                "project_id": project_id,
                "latest_session": latest,
                "sessions": sessions,
                "strategy_profile": profile,
            },
            HTTPStatus.OK,
        )

    def _handle_original_memory_summarize(self, project_id: str, body: dict[str, Any]) -> None:
        dry_run = bool(body.get("dry_run", False))
        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            sessions = store.list_chat_sessions(project_id, limit=20)
            existing = store.get_user_strategy_profile(project_id)

        distilled = distill_user_strategy_profile(
            sessions,
            existing_profile=existing,
            project_brief=project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None,
            dry_run=dry_run,
        )
        with ProjectStore(self.cfg.db_path) as store:
            saved = store.upsert_user_strategy_profile(
                project_id,
                distilled.get("preferences") or {},
                str(distilled.get("summary_markdown") or ""),
            )
        self._send_json(
            {
                "ok": True,
                "project_id": project_id,
                "strategy_profile": saved,
            },
            HTTPStatus.OK,
        )

    def _handle_original_chat(self, project_id: str, body: dict[str, Any]) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        raw_messages = body.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            self._send_json({"error": "messages 必须为非空对话列表"}, HTTPStatus.BAD_REQUEST)
            return

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return

        dry_run = bool(body.get("dry_run", False))
        raw_sid = body.get("session_id")
        session_id = int(raw_sid) if raw_sid is not None and str(raw_sid).strip().isdigit() else None
        raw_plats = body.get("platforms")
        target_platforms = (
            [str(p).strip().lower() for p in raw_plats if str(p).strip().lower() in SUPPORTED_PLATFORMS]
            if isinstance(raw_plats, list) and raw_plats
            else None
        )
        res = run_original_interview_turn(
            raw_messages,
            project_brief=project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None,
            target_platforms=target_platforms,
            dry_run=dry_run,
        )

        persisted_msgs = list(raw_messages)
        if res.get("reply"):
            persisted_msgs.append({"role": "assistant", "content": str(res["reply"])})

        with ProjectStore(self.cfg.db_path) as store:
            saved_sess = store.save_chat_session(
                project_id,
                persisted_msgs,
                session_id=session_id,
                title=str(res.get("summary_title") or ""),
                summary_outline=str(res.get("summary_outline") or ""),
            )
            user_count = sum(
                1
                for m in persisted_msgs
                if isinstance(m, dict) and str(m.get("role") or "").strip().lower() == "user"
            )
            profile = store.get_user_strategy_profile(project_id)
            if user_count >= 2:
                all_sessions = store.list_chat_sessions(project_id, limit=15)
                distilled = distill_user_strategy_profile(
                    all_sessions,
                    existing_profile=profile,
                    project_brief=project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None,
                    dry_run=dry_run,
                )
                profile = store.upsert_user_strategy_profile(
                    project_id,
                    distilled.get("preferences") or {},
                    str(distilled.get("summary_markdown") or ""),
                )

        self._send_json(
            {
                **res,
                "session_id": saved_sess["id"],
                "strategy_profile": profile,
            },
            HTTPStatus.OK,
        )

    def _handle_original_upload_media(self, project_id: str) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        safe_pid = str(project_id or "").strip()
        if not _SAFE_PROJECT_ID_RE.fullmatch(safe_pid) or ".." in safe_pid or "/" in safe_pid or "\\" in safe_pid:
            self._send_json({"error": f"Invalid project_id: {project_id!r}"}, HTTPStatus.BAD_REQUEST)
            return

        content_length_raw = self.headers.get("Content-Length", "0")
        try:
            content_length = int(content_length_raw)
        except ValueError:
            self._send_json({"error": "Invalid Content-Length header"}, HTTPStatus.BAD_REQUEST)
            return
        if content_length <= 0:
            self._send_json({"error": "上传内容不能为空"}, HTTPStatus.BAD_REQUEST)
            return
        if content_length > MAX_UPLOAD_BODY_BYTES:
            self._send_json(
                {"error": "上传体积超过 300 MB 上限，请压缩后再试"},
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return

        raw_body = self.rfile.read(content_length)
        content_type = str(self.headers.get("Content-Type") or "")
        if "multipart/form-data" in content_type.lower():
            try:
                fields, files = parse_multipart_form_data(content_type, raw_body)
            except ValueError as exc:
                self._send_json({"error": f"multipart 解析失败: {exc}"}, HTTPStatus.BAD_REQUEST)
                return
        else:
            self._send_json(
                {"error": "请使用 multipart/form-data 上传图片或视频文件"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        if not files:
            self._send_json({"error": "请至少选择 1 个图片或视频文件"}, HTTPStatus.BAD_REQUEST)
            return

        detected_types: set[str] = set()
        for fitem in files:
            fname = Path(str(fitem.get("filename") or "")).name
            ext = Path(fname).suffix.lower()
            data = fitem.get("data") or b""
            if not data:
                self._send_json({"error": f"文件为空: {fname or '未命名'}"}, HTTPStatus.BAD_REQUEST)
                return
            if ext in ALLOWED_IMAGE_UPLOAD_EXTS:
                detected_types.add("image")
            elif ext in ALLOWED_VIDEO_UPLOAD_EXTS:
                detected_types.add("video")
            else:
                self._send_json(
                    {
                        "error": f"不支持的文件格式 {ext or '(无扩展名)'}，图片仅支持 .png/.jpg/.jpeg/.webp，视频仅支持 .mp4/.mov"
                    },
                    HTTPStatus.BAD_REQUEST,
                )
                return

        if len(detected_types) > 1:
            self._send_json(
                {"error": "不能同时混传图片与视频，请分批上传（图片 1~9 张，或短视频 1 个）"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        media_type = next(iter(detected_types))
        if media_type == "image" and len(files) > 9:
            self._send_json({"error": "单次最多上传 9 张图片"}, HTTPStatus.BAD_REQUEST)
            return
        if media_type == "video" and len(files) > 1:
            self._send_json({"error": "单次仅支持上传 1 个短视频文件"}, HTTPStatus.BAD_REQUEST)
            return

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(safe_pid)
            if not project:
                self._send_json({"error": f"Project not found: {safe_pid}"}, HTTPStatus.NOT_FOUND)
                return
            saved_trends = store.list_saved_hot_trends(safe_pid)

        saved_trend_titles = [
            str(t.get("title") or "").strip()
            for t in saved_trends
            if str(t.get("title") or "").strip()
        ]

        user_note = str(fields.get("user_note") or "").strip()
        topic_title = str(fields.get("topic_title") or fields.get("title") or "").strip()
        dry_run = str(fields.get("dry_run") or "").strip().lower() in ("1", "true", "yes")
        x_lang = "zh" if str(fields.get("x_lang") or "en").strip().lower() == "zh" else "en"
        raw_video_en_mode = str(fields.get("video_en_mode") or "dub_and_sub").strip().lower()
        if raw_video_en_mode not in ("dub_and_sub", "sub_only", "keep_original"):
            self._send_json(
                {"error": f"Invalid video_en_mode: {raw_video_en_mode!r} (expected dub_and_sub|sub_only|keep_original)"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        video_en_mode = raw_video_en_mode

        raw_plats_field = str(fields.get("platforms") or "").strip()
        parsed_plats: list[str] = []
        if raw_plats_field:
            if raw_plats_field.startswith("["):
                try:
                    loaded = json.loads(raw_plats_field)
                    if isinstance(loaded, list):
                        parsed_plats = [str(p).strip().lower() for p in loaded]
                except ValueError:
                    parsed_plats = []
            else:
                parsed_plats = [p.strip().lower() for p in raw_plats_field.split(",") if p.strip()]
        target_platforms = [p for p in parsed_plats if p in SUPPORTED_PLATFORMS]
        if not target_platforms:
            target_platforms = ["xiaohongshu", "wechat"] if media_type == "image" else ["douyin", "channels"]
        target_platforms = list(dict.fromkeys(target_platforms))

        today_str = dt.date.today().isoformat()
        hash_seed = f"{safe_pid}|{media_type}|{topic_title}|{user_note}|{dt.datetime.now(dt.timezone.utc).isoformat()}"
        hash8 = hashlib.sha256(hash_seed.encode("utf-8")).hexdigest()[:8]
        drafts_base = self.cfg.drafts_root.resolve()
        bundle_dir = (drafts_base / safe_pid / today_str / f"upload-{hash8}").resolve()
        try:
            bundle_dir.relative_to(drafts_base)
        except ValueError:
            self._send_json({"error": "Blocked unsafe bundle path"}, HTTPStatus.BAD_REQUEST)
            return

        raw_dir = bundle_dir / "_raw_uploads"
        raw_dir.mkdir(parents=True, exist_ok=True)
        saved_paths: list[Path] = []
        for idx, fitem in enumerate(files, start=1):
            orig_name = Path(str(fitem.get("filename") or f"file_{idx}")).name
            ext = Path(orig_name).suffix.lower()
            stem = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", Path(orig_name).stem).strip("_") or f"media_{idx:02d}"
            dest = raw_dir / f"{idx:02d}_{stem[:40]}{ext}"
            dest.write_bytes(fitem["data"])
            saved_paths.append(dest)

        gen_res = generate_caption_bundle_for_user_media(
            media_type=media_type,
            saved_media_files=saved_paths,
            output_dir=bundle_dir,
            user_note=user_note,
            topic_title=topic_title,
            project_brief=project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None,
            platforms=target_platforms,
            dry_run=dry_run,
            hot_trends=saved_trend_titles,
            x_lang=x_lang,
            video_en_mode=video_en_mode,
        )

        created: list[dict[str, Any]] = []
        plat_map = gen_res.get("platforms") or {}
        with ProjectStore(self.cfg.db_path) as store:
            for plat in target_platforms:
                p_info = plat_map.get(plat) or {}
                rec_title = str(p_info.get("title") or gen_res.get("title") or topic_title or "自有素材草稿")
                rec = store.create_draft_record(
                    safe_pid,
                    source_type="user_upload",
                    source_ref=f"upload:{hash8}",
                    platform=plat,
                    title=rec_title,
                    status="draft_generated",
                    draft_dir=str(bundle_dir),
                )
                rec["media_ready"] = self._is_draft_media_ready(plat, str(bundle_dir))
                rec["has_english_video"] = False
                created.append(rec)

        overseas_created = [rec for rec in created if rec.get("platform") in GLOBAL_PLATFORMS]
        en_video_bg_started = False
        en_video_result: dict[str, Any] | None = None
        if (
            media_type == "video"
            and x_lang == "en"
            and video_en_mode != "keep_original"
            and overseas_created
        ):
            import video_maker  # noqa: E402

            src_mp4 = bundle_dir / "video" / "short_video.mp4"
            en_mp4 = bundle_dir / "video" / "short_video_en.mp4"
            if dry_run:
                en_video_result = video_maker.translate_user_video_to_english(
                    src_mp4,
                    en_mp4,
                    mode=video_en_mode,
                    title_hint=topic_title,
                    note_hint=user_note,
                    dry_run=True,
                )
                has_en_now = en_mp4.is_file() and en_mp4.stat().st_size > 0
                for rec in created:
                    rec["has_english_video"] = has_en_now
                    rec["media_ready"] = self._is_draft_media_ready(rec["platform"], str(bundle_dir))
            else:
                overseas_ids = [int(r["id"]) for r in overseas_created]
                for rec in overseas_created:
                    rec["media_generating"] = True
                server_ref = self.server

                def _bg_translate_uploaded_video() -> None:
                    lock = server_ref.get_bundle_lock(f"{bundle_dir.resolve()}::video_en")
                    with lock:
                        if en_mp4.is_file() and en_mp4.stat().st_size > 0:
                            return
                        res_en = video_maker.translate_user_video_to_english(
                            src_mp4,
                            en_mp4,
                            mode=video_en_mode,
                            title_hint=topic_title,
                            note_hint=user_note,
                            dry_run=False,
                        )
                        if not res_en.get("ok"):
                            raise RuntimeError(str(res_en.get("error") or "英文视频翻译失败"))

                server_ref.submit_media_job(overseas_ids, _bg_translate_uploaded_video, is_video=True)
                en_video_bg_started = True

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "source_type": "user_upload",
                "media_type": media_type,
                "x_lang": x_lang,
                "video_en_mode": video_en_mode,
                "english_video_generating": en_video_bg_started,
                **({"english_video_result": en_video_result} if en_video_result is not None else {}),
                "title": gen_res.get("title") or topic_title,
                "bundle_dir": str(bundle_dir),
                "suggested_hashtags": gen_res.get("suggested_trending_hashtags") or [],
                "drafts": created,
                "created_drafts": created,
            },
            HTTPStatus.CREATED,
        )

    def _handle_original_generate(self, project_id: str, body: dict[str, Any]) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        user_input = str(body.get("user_input") or "").strip()
        raw_messages = body.get("messages")
        if not user_input and isinstance(raw_messages, list) and raw_messages:
            user_input = synthesize_conversation_to_original_input(raw_messages)
        if not user_input:
            self._send_json({"error": "请输入核心观点、大纲或初稿内容"}, HTTPStatus.BAD_REQUEST)
            return

        raw_mode = str(body.get("input_mode") or ("outline" if isinstance(raw_messages, list) and raw_messages else "idea")).strip().lower()
        input_mode = raw_mode if raw_mode in ORIGINAL_INPUT_MODES else "idea"
        raw_style = str(body.get("style") or "sharp_opinion").strip().lower()
        style = raw_style if raw_style in ORIGINAL_STYLE_PRESETS else "sharp_opinion"
        topic_title = str(body.get("topic_title") or body.get("title") or "").strip()
        dry_run = bool(body.get("dry_run", False))
        auto_generate_media = bool(body.get("auto_generate_media", False))
        raw_video_mode = str(body.get("video_mode") or "story_broll").strip() or "story_broll"
        x_lang = "zh" if str(body.get("x_lang") or "en").strip().lower() == "zh" else "en"

        raw_plats = body.get("platforms")
        if isinstance(raw_plats, list) and raw_plats:
            target_platforms = [
                str(p).strip().lower()
                for p in raw_plats
                if str(p).strip().lower() in SUPPORTED_PLATFORMS
            ]
        else:
            target_platforms = []
        if not target_platforms:
            target_platforms = ["xiaohongshu", "douyin", "wechat", "channels"]
        if self._is_global_platform_locked("x"):
            target_platforms = [p for p in target_platforms if p not in GLOBAL_PLATFORMS]
            if not target_platforms:
                self._send_json(
                    {"error": "当前套餐暂不支持海外平台，请勾选国内平台或升级矩阵出海版"},
                    HTTPStatus.FORBIDDEN,
                )
                return
        target_platforms = list(dict.fromkeys(target_platforms))

        content_fp = self._original_content_fingerprint(topic_title, user_input)
        force = bool(body.get("force", False))

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            if not force:
                gen_orig_map = self._collect_generated_original_fingerprints(store, project_id)
                existing_plats = gen_orig_map.get(content_fp, set())
                overlap = sorted(existing_plats & set(target_platforms))
                if overlap:
                    self._send_json(
                        {
                            "error": "当前原创内容已生成过草稿，请前往「草稿发布」查看；如需重新生成，请修改内容或继续对话补充新观点",
                            "code": "duplicate_original",
                            "fingerprint": content_fp,
                            "existing_platforms": sorted(existing_plats),
                        },
                        HTTPStatus.CONFLICT,
                    )
                    return
            saved_trends = store.list_saved_hot_trends(project_id)

        saved_trend_titles = [
            str(t.get("title") or "").strip()
            for t in saved_trends
            if str(t.get("title") or "").strip()
        ]
        today_str = dt.date.today().isoformat()
        hash_seed = f"{project_id}|{topic_title}|{user_input}|{dt.datetime.now(dt.timezone.utc).isoformat()}"
        hash8 = hashlib.sha256(hash_seed.encode("utf-8")).hexdigest()[:8]
        bundle_dir = self.cfg.drafts_root / project_id / today_str / f"original-{hash8}"

        def _execute_original(progress_cb: Any = None) -> dict[str, Any]:
            if progress_cb:
                progress_cb(f"正在用 AI 撰写 {len(target_platforms)} 平台原创差异化文案...", 25)
            gen_res = generate_original_to_platforms(
                topic_title,
                user_input,
                output_dir=bundle_dir,
                project_brief=project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None,
                input_mode=input_mode,
                style=style,
                platforms=target_platforms,
                dry_run=dry_run,
                render_png=False,
                hot_trends=saved_trend_titles,
                x_lang=x_lang,
            )
            if progress_cb:
                progress_cb("正在将原创草稿同步入库至「草稿发布」...", 85)
            created: list[dict[str, Any]] = []
            plat_map = gen_res.get("platforms") or {}
            with ProjectStore(self.cfg.db_path) as store:
                for plat in target_platforms:
                    p_info = plat_map.get(plat) or {}
                    rec_title = str(p_info.get("title") or gen_res.get("title") or topic_title or "原创草稿")
                    rec = store.create_draft_record(
                        project_id,
                        source_type="original",
                        source_ref=f"original_fp:{content_fp}",
                        platform=plat,
                        title=rec_title,
                        status="draft_generated",
                        draft_dir=str(bundle_dir),
                    )
                    created.append(rec)

            auto_media_started_ids: list[int] = []
            if auto_generate_media and not dry_run and created:
                import video_maker  # noqa: E402

                try:
                    resolved_video_mode = video_maker.normalize_video_mode(raw_video_mode)
                except ValueError:
                    resolved_video_mode = "story_broll"

                server_ref = self.server
                auto_media_started_ids = [int(rec["id"]) for rec in created]
                has_video_target = any(r["platform"] in ("douyin", "channels", "bilibili", "tiktok") for r in created)

                def _bg_auto_media() -> None:
                    if any(r["platform"] in ("wechat", "xiaohongshu") for r in created):
                        with server_ref.get_bundle_lock(f"{bundle_dir.resolve()}::text_media"):
                            self._materialize_draft_bundle(project, created[0], dry_run=False)
                    if has_video_target:
                        with server_ref.get_bundle_lock(f"{bundle_dir.resolve()}::video_zh"):
                            short_mp4 = bundle_dir / "video" / "short_video.mp4"
                            if not short_mp4.is_file() or short_mp4.stat().st_size <= 0:
                                video_maker.generate_short_video_for_bundle(
                                    bundle_dir,
                                    video_mode=resolved_video_mode,
                                    dialogue=False,
                                    dry_run=False,
                                )

                server_ref.submit_media_job(auto_media_started_ids, _bg_auto_media, is_video=has_video_target)
            return {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "source_type": "original",
                "fingerprint": content_fp,
                "input_mode": input_mode,
                "style": style,
                "bundle_dir": str(bundle_dir),
                "created_drafts": created,
                "platforms_generated": [r["platform"] for r in created],
                "suggested_hashtags": gen_res.get("suggested_trending_hashtags") or [],
                "auto_media_started": bool(auto_media_started_ids),
                "auto_media_draft_ids": auto_media_started_ids,
                "notice": "已自动转入后台生成配套图片/视频" if auto_media_started_ids else "",
            }

        if bool(body.get("async_job", False)):
            display_title = topic_title or user_input[:36]
            job, already_running = self.server.start_writing_job(
                project_id,
                kind="original",
                title=display_title,
                dedup_key=f"original:{content_fp}",
                platforms=target_platforms,
                fn=_execute_original,
            )
            self._send_json(
                {
                    "ok": True,
                    "draft_only": DRAFT_ONLY,
                    "async_job": True,
                    "already_running": already_running,
                    "fingerprint": content_fp,
                    "job": job,
                },
                HTTPStatus.OK if already_running else HTTPStatus.ACCEPTED,
            )
            return

        sync_res = _execute_original()
        self._send_json(
            {
                "ok": sync_res["ok"],
                "draft_only": sync_res["draft_only"],
                "source_type": sync_res["source_type"],
                "fingerprint": content_fp,
                "input_mode": sync_res["input_mode"],
                "style": sync_res["style"],
                "bundle_dir": sync_res["bundle_dir"],
                "created_drafts": sync_res["created_drafts"],
                "suggested_hashtags": sync_res["suggested_hashtags"],
                "auto_media_started": sync_res["auto_media_started"],
                "auto_media_draft_ids": sync_res["auto_media_draft_ids"],
            },
            HTTPStatus.OK,
        )

    def _handle_update_platform_limits(self, project_id: str, body: dict[str, Any]) -> None:
        raw_limits = body.get("limits")
        raw_acct_limits = body.get("account_limits")
        if raw_limits is None and raw_acct_limits is None:
            self._send_json({"error": "缺少合法的 limits 对象"}, HTTPStatus.BAD_REQUEST)
            return
        if raw_limits is not None and not isinstance(raw_limits, dict):
            self._send_json({"error": "缺少合法的 limits 对象"}, HTTPStatus.BAD_REQUEST)
            return

        parsed_limits: dict[str, int] = {}
        for k, v in (raw_limits or {}).items():
            if isinstance(v, bool):
                self._send_json({"error": f"每日上限必须为整数: {k}={v!r}"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                parsed_limits[str(k).strip().lower()] = max(0, min(50, int(v)))
            except (TypeError, ValueError):
                self._send_json({"error": f"每日上限必须为整数: {k}={v!r}"}, HTTPStatus.BAD_REQUEST)
                return

        parsed_acct_limits: list[tuple[str, str, int]] = []
        if isinstance(raw_acct_limits, list):
            for entry in raw_acct_limits:
                if not isinstance(entry, dict):
                    continue
                p_key = str(entry.get("platform") or "").strip().lower()
                a_id = str(entry.get("account_id") or "").strip().lower()
                raw_v = entry.get("daily_limit")
                if not p_key or not a_id or p_key not in SUPPORTED_PLATFORMS or isinstance(raw_v, bool):
                    continue
                try:
                    parsed_acct_limits.append((p_key, a_id, max(0, min(50, int(raw_v)))))
                except (TypeError, ValueError):
                    self._send_json({"error": f"账号每日上限必须为整数: {p_key}/{a_id}={raw_v!r}"}, HTTPStatus.BAD_REQUEST)
                    return

        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            updated = store.update_daily_publish_limits(project_id, parsed_limits)
            # Also persist default daily limits for all 13 platforms (extra domestic + global)
            for plat, lim in parsed_limits.items():
                if plat in SUPPORTED_PLATFORMS:
                    store.update_platform_account(project_id, plat, "default", daily_limit=lim)
            # Persist explicit per-account daily limits (default or matrix sub-accounts)
            for p_key, a_id, lim in parsed_acct_limits:
                try:
                    store.update_platform_account(project_id, p_key, a_id, daily_limit=lim)
                except KeyError:
                    continue
            counts = store.count_today_pushed_by_platform(project_id)
            all_accts = store.list_platform_accounts(project_id)

        all_daily_limits: dict[str, int] = {}
        for a in all_accts:
            if str(a.get("account_id") or "") == "default":
                all_daily_limits[str(a.get("platform") or "")] = int(a.get("daily_limit", 1))

        self._send_json(
            {
                "ok": True,
                "project_id": project_id,
                "daily_limits": updated,
                "all_daily_limits": all_daily_limits,
                "today_pushed_counts": counts,
            },
            HTTPStatus.OK,
        )

    def _handle_platform_login(
        self, project_id: str, platform: str, body: dict[str, Any]
    ) -> None:
        plat = platform.strip().lower()
        if plat not in SUPPORTED_PLATFORMS:
            self._send_json(
                {"error": f"不支持的平台: {plat}（可选: {', '.join(SUPPORTED_PLATFORMS)}）"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return

        proj_profile_root = self.cfg.profile_root / project_id
        prof_dir = get_project_profile_dir(project_id, plat, root=self.cfg.profile_root)
        dry_run = bool(body.get("dry_run", False))
        wait_s = max(30, int(body.get("login_wait_seconds", 180)))
        if dry_run:
            self._send_json(
                {
                    "ok": True,
                    "status": "login_browser_launched",
                    "dry_run": True,
                    "project_id": project_id,
                    "platform": plat,
                    "profile_dir": str(prof_dir),
                }
            )
            return

        if bool(body.get("unified", True)):
            res = ensure_unified_browser(project_id, profile_root=self.cfg.profile_root)
            self._send_json(
                {
                    "ok": bool(res.get("ok")),
                    "status": "login_browser_launched",
                    "dry_run": False,
                    "unified_browser": True,
                    "cdp_url": res.get("cdp_url", ""),
                    "project_id": project_id,
                    "platform": plat,
                    "profile_dir": res.get("profile_dir", str(prof_dir)),
                    "error": res.get("error", ""),
                },
                HTTPStatus.ACCEPTED if res.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "push_to_draft_box.py"),
            "--login",
            "--platforms",
            plat,
            "--profile-root",
            str(proj_profile_root),
            "--login-wait-seconds",
            str(wait_s),
        ]
        proc = subprocess.Popen(cmd, cwd=str(self.cfg.repo_root))
        self._send_json(
            {
                "ok": True,
                "status": "login_browser_launched",
                "dry_run": False,
                "pid": proc.pid,
                "project_id": project_id,
                "platform": plat,
                "profile_dir": str(prof_dir),
            },
            HTTPStatus.ACCEPTED,
        )

    @staticmethod
    def _collect_project_benchmark_redact_names(
        store: ProjectStore,
        project_id: str,
        project_name: str = "",
        *,
        project: dict[str, Any] | None = None,
    ) -> list[str]:
        proj = project if isinstance(project, dict) else (store.get_project(project_id) or {})
        own = str(project_name or proj.get("name") or "").strip()
        out: list[str] = []
        seen: set[str] = set()
        for acc in proj.get("benchmark_accounts") or []:
            if not isinstance(acc, dict):
                continue
            for raw_n in (acc.get("name"), acc.get("id"), acc.get("account_name"), acc.get("account_id")):
                s = str(raw_n or "").strip()
                if len(s) < 2 or (own and s == own):
                    continue
                if s.lower() not in seen:
                    seen.add(s.lower())
                    out.append(s)
        return out

    @staticmethod
    def _norm_hot_key(raw: str | None) -> str:
        return re.sub(r"\s+", " ", str(raw or "").strip()).lower()

    @classmethod
    def _collect_generated_hot_trend_keys(
        cls,
        store: ProjectStore,
        project_id: str,
    ) -> tuple[set[str], set[str]]:
        """Collect normalized (urls, titles) for all hot_trend drafts already generated for this project."""
        gen_urls: set[str] = set()
        gen_titles: set[str] = set()
        seen_dirs: set[str] = set()
        for d in store.list_drafts(project_id, limit=500):
            if str(d.get("source_type") or "").strip().lower() != "hot_trend":
                continue
            ref = str(d.get("source_ref") or "").strip()
            if ref:
                nk = cls._norm_hot_key(ref)
                if ref.lower().startswith(("http://", "https://")):
                    gen_urls.add(nk)
                else:
                    gen_titles.add(nk)
            t = str(d.get("title") or "").strip()
            if t:
                gen_titles.add(cls._norm_hot_key(t))
            ddir = str(d.get("draft_dir") or "").strip()
            if ddir and ddir not in seen_dirs:
                seen_dirs.add(ddir)
                art_path = Path(ddir) / "source" / "article.json"
                if art_path.is_file():
                    try:
                        art = json.loads(art_path.read_text(encoding="utf-8"))
                        au = str(art.get("url") or "").strip()
                        at = str(art.get("title") or "").strip()
                        if au:
                            gen_urls.add(cls._norm_hot_key(au))
                        if at:
                            gen_titles.add(cls._norm_hot_key(at))
                    except (OSError, ValueError):
                        pass
        return gen_urls, gen_titles

    @classmethod
    def _collect_generated_benchmark_keys(
        cls,
        store: ProjectStore,
        project_id: str,
    ) -> tuple[set[str], set[str]]:
        """Collect normalized (urls, titles) for benchmark articles that already have generated drafts."""
        gen_urls: set[str] = set()
        gen_titles: set[str] = set()
        seen_dirs: set[str] = set()
        for d in store.list_drafts(project_id, limit=500):
            st_type = str(d.get("source_type") or "").strip().lower()
            if st_type not in ("benchmark_today", "benchmark_history"):
                continue
            ddir = str(d.get("draft_dir") or "").strip()
            status = str(d.get("status") or "").strip().lower()
            if not ddir and status not in ("in_draft_box", "published"):
                continue
            ref = str(d.get("source_ref") or "").strip()
            if ref:
                nk = cls._norm_hot_key(ref)
                if ref.lower().startswith(("http://", "https://")):
                    gen_urls.add(nk)
                else:
                    gen_titles.add(nk)
            t = str(d.get("title") or "").strip()
            if t:
                gen_titles.add(cls._norm_hot_key(t))
            if ddir and ddir not in seen_dirs:
                seen_dirs.add(ddir)
                art_path = Path(ddir) / "source" / "article.json"
                if art_path.is_file():
                    try:
                        art = json.loads(art_path.read_text(encoding="utf-8"))
                        au = str(art.get("url") or "").strip()
                        at = str(art.get("title") or "").strip()
                        if au:
                            gen_urls.add(cls._norm_hot_key(au))
                        if at:
                            gen_titles.add(cls._norm_hot_key(at))
                    except (OSError, ValueError):
                        pass
        return gen_urls, gen_titles

    @classmethod
    def _collect_generated_weekly_topic_ids(
        cls,
        store: ProjectStore,
        project_id: str,
    ) -> dict[str, set[str]]:
        """Map weekly topic_id -> set of platforms that already have generated drafts."""
        out: dict[str, set[str]] = {}
        for d in store.list_drafts(project_id, limit=500):
            if str(d.get("source_type") or "").strip().lower() != "weekly_topic":
                continue
            ref = str(d.get("source_ref") or "").strip()
            if not ref:
                continue
            ddir = str(d.get("draft_dir") or "").strip()
            status = str(d.get("status") or "").strip().lower()
            if not ddir and status not in ("draft_generated", "in_draft_box", "published"):
                continue
            plat = str(d.get("platform") or "").strip().lower()
            if plat:
                out.setdefault(ref, set()).add(plat)
        return out

    @classmethod
    def _original_content_fingerprint(cls, topic_title: str, user_input: str) -> str:
        """Compute deterministic 12-hex content fingerprint for original creation dedup."""
        norm_title = re.sub(r"\s+", " ", (topic_title or "").strip())
        norm_input = re.sub(r"\s+", " ", (user_input or "").strip())
        return hashlib.sha256(f"{norm_title}||{norm_input}".encode("utf-8")).hexdigest()[:12]

    @classmethod
    def _collect_generated_original_fingerprints(
        cls,
        store: ProjectStore,
        project_id: str,
    ) -> dict[str, set[str]]:
        """Map original content fingerprint -> set of platforms already generated."""
        out: dict[str, set[str]] = {}
        for d in store.list_drafts(project_id, limit=500):
            if str(d.get("source_type") or "").strip().lower() != "original":
                continue
            ref = str(d.get("source_ref") or "").strip()
            if not ref.startswith("original_fp:"):
                continue
            fp = ref.split(":", 1)[1].strip()
            plat = str(d.get("platform") or "").strip().lower()
            if fp and plat:
                out.setdefault(fp, set()).add(plat)
        return out

    def _handle_hot_trends_refresh(self, project_id: str, body: dict[str, Any]) -> None:
        dry_run = bool(body.get("dry_run", True))
        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            recent_bench_items = store.list_benchmark_items(project_id, range_mode="10d")[:8]
            benchmark_redact_names = self._collect_project_benchmark_redact_names(
                store, project_id, str(project.get("name") or "")
            )
            gen_hot_urls, gen_hot_titles = self._collect_generated_hot_trend_keys(store, project_id)

        brief = project.get("product_brief") if isinstance(project.get("product_brief"), dict) else {}
        proj_name = str(project.get("name") or project_id)
        intro_text = str(brief.get("intro") or "").strip()
        positioning = str(brief.get("positioning") or "独立科技与效率观察").strip()
        is_pet_project = any(k in f"{proj_name} {positioning} {intro_text}" for k in ("宠物", "萌宠", "Petenna"))

        sources_example = self.cfg.repo_root / "content" / "topic_sources.example.json"
        sources_data = (
            json.loads(sources_example.read_text(encoding="utf-8"))
            if sources_example.is_file()
            else {}
        )
        body_keywords = _parse_keyword_tokens(body.get("keywords"), max_items=12) if "keywords" in body else []
        extracted_keywords = extract_project_hot_keywords(proj_name, brief)
        has_custom_profile = bool(
            body_keywords
            or intro_text
            or _parse_keyword_tokens(brief.get("keywords"), max_items=12)
            or str(brief.get("selling_points") or "").strip()
        )
        if body_keywords:
            keywords = body_keywords
        elif has_custom_profile:
            keywords = extracted_keywords
        else:
            keywords = (
                (sources_data.get("niche_keywords") if is_pet_project else None)
                or extracted_keywords
                or list(DEFAULT_TECH_KEYWORDS)
            )
        configured_feeds = list(brief.get("hot_feeds") or sources_data.get("hot_feeds") or [])
        live_feeds = configured_feeds + [
            f for f in DEFAULT_TECH_RSS_FEEDS if f["url"] not in {str(x.get("url") or "") for x in configured_feeds}
        ]

        if dry_run:
            if recent_bench_items and not is_pet_project:
                raw_trends = [
                    {
                        "title": redact_benchmark_mentions(
                            str(it.get("title") or ""), extra_names=benchmark_redact_names or None
                        ),
                        "source": "近期科技热点",
                        "url": str(it.get("url") or ""),
                    }
                    for it in recent_bench_items
                    if redact_benchmark_mentions(
                        str(it.get("title") or ""), extra_names=benchmark_redact_names or None
                    )
                ]
            else:
                raw_trends = list(DEFAULT_MOCK_HOT_TRENDS)
        else:
            raw_trends: list[dict[str, Any]] = []
            if has_custom_profile:
                search_kws = [k for k in keywords[:4] if str(k).strip()]
                seen_keys: set[str] = set()

                def _fetch_kw_rss(kw: str) -> tuple[str, list[dict[str, Any]]]:
                    try:
                        rss_url = build_public_search_rss_url(kw)
                        items = fetch_account_feed(rss_url, timeout_s=6, retries=1)
                        return kw, (items[:4] if isinstance(items, list) else [])
                    except Exception:
                        return kw, []

                if search_kws:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(search_kws))) as pool:
                        futs = [pool.submit(_fetch_kw_rss, kw) for kw in search_kws]
                        for fut in futs:
                            try:
                                kw, kw_items = fut.result()
                            except Exception:
                                continue
                            for it in kw_items:
                                if not isinstance(it, dict):
                                    continue
                                t_raw = str(it.get("title") or "").strip()
                                u_raw = str(it.get("url") or "").strip()
                                dedup_key = (u_raw or t_raw).lower()
                                if not t_raw or dedup_key in seen_keys or t_raw.lower() in seen_keys:
                                    continue
                                seen_keys.add(dedup_key)
                                seen_keys.add(t_raw.lower())
                                raw_trends.append(
                                    {
                                        "title": t_raw,
                                        "source": f"实时热点 · {kw}",
                                        "url": u_raw,
                                        "matched_keyword": kw,
                                    }
                                )
                                if len(raw_trends) >= 16:
                                    break
                            if len(raw_trends) >= 16:
                                break

                if len(raw_trends) < 3:
                    extra_live = fetch_public_hot_trends(
                        live_feeds,
                        keywords=keywords,
                        timeout_s=6,
                        limit=12,
                    )
                    for it in extra_live:
                        t_raw = str(it.get("title") or "").strip()
                        u_raw = str(it.get("url") or "").strip()
                        dedup_key = (u_raw or t_raw).lower()
                        if not t_raw or dedup_key in seen_keys or t_raw.lower() in seen_keys:
                            continue
                        seen_keys.add(dedup_key)
                        seen_keys.add(t_raw.lower())
                        raw_trends.append(it)
                        if len(raw_trends) >= 16:
                            break
            else:
                raw_trends = fetch_public_hot_trends(
                    live_feeds,
                    keywords=keywords,
                    timeout_s=8,
                    limit=8,
                )
            if not raw_trends and recent_bench_items:
                raw_trends = [
                    {
                        "title": redact_benchmark_mentions(
                            str(it.get("title") or ""), extra_names=benchmark_redact_names or None
                        ),
                        "source": "近期科技热点",
                        "url": str(it.get("url") or ""),
                    }
                    for it in recent_bench_items
                    if redact_benchmark_mentions(
                        str(it.get("title") or ""), extra_names=benchmark_redact_names or None
                    )
                ]
            if not raw_trends and is_pet_project:
                raw_trends = list(DEFAULT_MOCK_HOT_TRENDS)

        intro_first_sentence = (
            next((s.strip() for s in re.split(r"[。！？!?;\n\r]+", intro_text) if s.strip()), "")[:26]
            if intro_text
            else ""
        )
        profile_snippet = intro_first_sentence or (positioning[:26] if positioning != "独立科技与效率观察" else "")

        enriched: list[dict[str, str]] = []
        filtered_generated_count = 0
        for item in raw_trends:
            title = redact_benchmark_mentions(
                str(item.get("title") or "").strip(), extra_names=benchmark_redact_names or None
            )
            if not title:
                continue
            item_url = str(item.get("url") or "").strip()
            if (item_url and self._norm_hot_key(item_url) in gen_hot_urls) or (
                self._norm_hot_key(title) in gen_hot_titles
            ):
                filtered_generated_count += 1
                continue
            matched_kw = str(item.get("matched_keyword") or "").strip()
            if is_pet_project and not intro_first_sentence:
                angle = f"从「{title[:18]}」切入，自然带出「{proj_name}」（{positioning[:22]}）的真实桌面使用画面"
            elif profile_snippet:
                angle = f"从「{title[:18]}」切入，紧扣「{proj_name}」（{profile_snippet}）的产品卖点与受众痛点给出实操方案"
            else:
                angle = f"从「{title[:18]}」切入，结合「{proj_name}」视角拆解核心变化与实操启示"
            entry: dict[str, str] = {
                "title": title,
                "source": str(item.get("source") or "public_feed"),
                "url": item_url,
                "angle_suggestion": angle,
            }
            if matched_kw:
                entry["matched_keyword"] = matched_kw
            enriched.append(entry)
            if len(enriched) >= 10:
                break
        self._send_json(
            {
                "project_id": project_id,
                "dry_run": dry_run,
                "items": enriched,
                "matched_keywords": keywords[:6],
                "has_custom_profile": has_custom_profile,
                "filtered_generated_count": filtered_generated_count,
                "generated_keys": {
                    "urls": sorted(gen_hot_urls),
                    "titles": sorted(gen_hot_titles),
                },
            }
        )

    @staticmethod
    def _resolve_overseas_cover_file(bdir: Path, plat: str) -> Path | None:
        """Resolve an English/text-free cover for overseas platforms; NEVER fall back to Chinese wechat/xhs covers."""
        p = str(plat or "").strip().lower()
        is_portrait = p in ("instagram", "tiktok")
        hero_primary = bdir / "visuals" / ("hero_portrait.png" if is_portrait else "hero_landscape.png")
        hero_secondary = bdir / "visuals" / ("hero_landscape.png" if is_portrait else "hero_portrait.png")
        for cand in (
            bdir / p / "cover_en.png",
            bdir / p / "cover.png",
            bdir / "wechat" / "cover_raw.png",
            bdir / "cover_raw.png",
            hero_primary,
            hero_secondary,
        ):
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        return None

    def _ensure_overseas_english_cover(
        self,
        bdir: Path,
        plat: str,
        *,
        brand_name: str = "",
        dry_run: bool = False,
    ) -> Path | None:
        """Render pure-English <plat>/cover.png on demand when an overseas draft lacks its own cover."""
        p = str(plat or "").strip().lower()
        if p not in GLOBAL_PLATFORMS or not bdir.is_dir():
            return None
        for existing in (bdir / p / "cover_en.png", bdir / p / "cover.png"):
            if existing.is_file() and existing.stat().st_size > 0:
                return existing
        pfile = bdir / p / "post.json"
        if not pfile.is_file():
            return self._resolve_overseas_cover_file(bdir, p)
        try:
            post_obj = json.loads(pfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._resolve_overseas_cover_file(bdir, p)
        from card_renderer import render_html_to_png, render_overseas_cover_html  # noqa: E402
        from image_generator import image_file_to_data_uri  # noqa: E402

        is_portrait = p in ("instagram", "tiktok")
        hero_cand = bdir / "visuals" / ("hero_portrait.png" if is_portrait else "hero_landscape.png")
        if not hero_cand.is_file():
            hero_cand = bdir / "visuals" / ("hero_landscape.png" if is_portrait else "hero_portrait.png")
        vis_uri = image_file_to_data_uri(hero_cand) if hero_cand.is_file() else None
        raw_body = re.sub(r"#\S+", "", str(post_obj.get("body") or "")).strip()
        sub_line = next((ln.strip(" -•*·") for ln in raw_body.splitlines() if ln.strip(" -•*·")), "")
        cov_lang = str(post_obj.get("lang") or "en").strip().lower()
        cov_html, cov_w, cov_h = render_overseas_cover_html(
            str(post_obj.get("title") or ""),
            sub_line,
            platform=p,
            brand_name=brand_name,
            visual_uri=vis_uri,
            tags=post_obj.get("tags") or [],
            lang=cov_lang,
        )
        cov_html_path = bdir / p / "cover.html"
        cov_png_path = bdir / p / "cover.png"
        cov_html_path.write_text(cov_html, encoding="utf-8")
        if not dry_run:
            res = render_html_to_png(cov_html_path, cov_png_path, width=cov_w, height=cov_h, render_png=True)
            if res.get("png_rendered") and cov_png_path.is_file():
                return cov_png_path
        return self._resolve_overseas_cover_file(bdir, p)

    def _handle_draft_detail(self, draft_id: int) -> None:
        with ProjectStore(self.cfg.db_path) as store:
            draft = store.get_draft(draft_id)
            if not draft:
                self._send_json({"error": f"Draft not found: {draft_id}"}, HTTPStatus.NOT_FOUND)
                return
            all_project_drafts = store.list_drafts(draft["project_id"], limit=200)

        siblings = [
            {
                "id": d["id"],
                "platform": d["platform"],
                "title": d["title"],
                "status": d["status"],
                "cover_path": d["cover_path"],
            }
            for d in all_project_drafts
            if (draft["draft_dir"] and d.get("draft_dir") == draft["draft_dir"])
            or (draft["source_ref"] and d.get("source_ref") == draft["source_ref"])
        ]

        content_detail: dict[str, Any] = {
            "title": draft["title"],
            "body": "",
            "spoken_script": "",
            "caption": "",
            "digest": "",
            "tags": [],
            "compliance_warnings": [],
            "cover_path": draft["cover_path"],
            "source_ref": draft.get("source_ref") or "",
            "preview_hint": "",
        }
        has_local_bundle = bool(draft["draft_dir"]) and Path(draft["draft_dir"]).is_dir()
        if has_local_bundle:
            bdir = Path(draft["draft_dir"])
            plat = draft["platform"]
            if plat in (
                "xiaohongshu",
                "douyin",
                "channels",
                "zhihu",
                "bilibili",
                "toutiao",
                "x",
                "facebook",
                "linkedin",
                "threads",
                "instagram",
                "tiktok",
            ):
                pfile = bdir / plat / "post.json"
                if pfile.is_file():
                    try:
                        obj = json.loads(pfile.read_text(encoding="utf-8"))
                        content_detail["title"] = obj.get("title") or draft["title"]
                        content_detail["body"] = obj.get("body") or obj.get("caption") or ""
                        content_detail["spoken_script"] = obj.get("spoken_script") or ""
                        content_detail["caption"] = obj.get("caption") or ""
                        content_detail["tags"] = obj.get("tags") or []
                        content_detail["compliance_warnings"] = obj.get("compliance_warnings") or []
                        if plat in ("x", "facebook", "linkedin", "threads", "instagram", "tiktok"):
                            content_detail["lang"] = obj.get("lang") or "en"
                            clean_cov = self._resolve_overseas_cover_file(bdir, plat)
                            if clean_cov is not None:
                                draft = dict(draft)
                                draft["cover_path"] = str(clean_cov)
                                draft["cover_asset_url"] = f"/api/asset?path={urllib.parse.quote(str(clean_cov), safe='')}"
                        if plat == "x":
                            content_detail["thread"] = obj.get("thread") or []
                    except ValueError:
                        pass
                elif plat in ("zhihu", "toutiao") and (bdir / "wechat" / "article.md").is_file():
                    content_detail["body"] = (bdir / "wechat" / "article.md").read_text(encoding="utf-8")
            elif plat == "wechat":
                mfile = bdir / "wechat" / "meta.json"
                mdfile = bdir / "wechat" / "article.md"
                if mfile.is_file():
                    try:
                        meta = json.loads(mfile.read_text(encoding="utf-8"))
                        content_detail["title"] = meta.get("title") or draft["title"]
                        content_detail["digest"] = meta.get("digest") or ""
                        content_detail["compliance_warnings"] = meta.get("compliance_warnings") or []
                    except ValueError:
                        pass
                if mdfile.is_file():
                    content_detail["body"] = mdfile.read_text(encoding="utf-8")
        else:
            content_detail["preview_hint"] = (
                "该条目来自对标/热点入库，点击「🚀 点击发布」时会自动生成文案与封面并打开草稿箱"
            )

        self._send_json(
            {
                "draft": draft,
                "content": content_detail,
                "siblings": siblings,
                "preview_hint": content_detail["preview_hint"],
                "source_ref": content_detail["source_ref"],
                "draft_only": DRAFT_ONLY,
            }
        )

    def _materialize_draft_bundle(
        self,
        project: dict[str, Any],
        draft: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Generate a local draft bundle on demand for a benchmark/hot draft missing draft_dir."""
        project_id = str(project["project_id"])
        example_topics = self.cfg.repo_root / "content" / "topics.example.json"
        base_brand: dict[str, Any] = {}
        if example_topics.is_file():
            try:
                base_brand = json.loads(example_topics.read_text(encoding="utf-8")).get("brand") or {}
            except ValueError:
                base_brand = {}
        merged_brand = {
            **base_brand,
            **(project.get("product_brief") or {}),
            "name": project["name"],
        }

        title = str(draft.get("title") or "").strip() or f"草稿 #{draft['id']}"
        source_ref = str(draft.get("source_ref") or "").strip()
        excerpt = ""
        if not dry_run and is_safe_public_http_url(source_ref):
            try:
                preview = fetch_public_article_preview(source_ref, timeout_s=6)
                excerpt = str(preview.get("excerpt") or "").strip()
            except Exception:
                excerpt = ""

        angle = (
            f"基于对标/热点文章《{title}》的核心观点与场景化改写：{excerpt[:260]}"
            if excerpt
            else f"基于对标/热点选题《{title}》，结合「{project['name']}」的真实日常使用场景进行原创化改写"
        )
        topic_id = f"draft-{draft['id']}"
        runtime_payload = {
            "brand": merged_brand,
            "topics": [
                {
                    "id": topic_id,
                    "title": title,
                    "angle": angle,
                    "cta_hint": f"结合「{project['name']}」的真实体验，欢迎在评论区聊聊你的想法",
                }
            ],
        }

        proj_out_dir = self.cfg.drafts_root / project_id
        proj_out_dir.mkdir(parents=True, exist_ok=True)
        runtime_topics_path = proj_out_dir / f"_draft_{draft['id']}_topic.json"
        runtime_topics_path.write_text(
            json.dumps(runtime_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        has_real_key = _has_effective_llm_key()
        pipeline_dry_run = bool(dry_run) or (not has_real_key)
        pipeline_no_png = bool(dry_run)

        res = run_daily_pipeline(
            topics_path=runtime_topics_path,
            topic_id=topic_id,
            out_dir=proj_out_dir,
            dry_run=pipeline_dry_run,
            no_png=pipeline_no_png,
            notify_wecom=False,
        )
        bundle_dir = Path(res["bundle_dir"])
        plat = str(draft.get("platform") or "xiaohongshu").strip().lower()
        if plat == "wechat":
            meta_path = bundle_dir / "wechat" / "meta.json"
            cover_candidates = (
                "wechat/cover.png",
                "xiaohongshu/cards/card_01.png",
                "wechat/cover.html",
            )
        else:
            meta_path = bundle_dir / plat / "post.json"
            cover_candidates = (
                f"{plat}/cards/card_01.png",
                f"{plat}/cards/card_01.html",
            )

        meta_obj = (
            json.loads(meta_path.read_text(encoding="utf-8"))
            if meta_path.is_file()
            else {}
        )
        warnings_count = len(meta_obj.get("compliance_warnings") or [])
        cover_path = ""
        for cand in cover_candidates:
            cpath = bundle_dir / cand
            if cpath.is_file():
                cover_path = str(cpath)
                break

        with ProjectStore(self.cfg.db_path) as store:
            return store.update_draft_bundle(
                draft["id"],
                draft_dir=str(bundle_dir),
                cover_path=cover_path,
                warnings_count=warnings_count,
            )

    @staticmethod
    def _is_draft_media_ready(platform: str, draft_dir: str) -> bool:
        if not draft_dir:
            return False
        base = Path(draft_dir)
        if not base.is_dir():
            return False
        plat = (platform or "").strip().lower()
        if plat in ("douyin", "bilibili"):
            mp4 = base / "video" / "short_video.mp4"
            return mp4.is_file() and mp4.stat().st_size > 0
        if plat == "tiktok":
            en_mp4 = base / "video" / "short_video_en.mp4"
            zh_mp4 = base / "video" / "short_video.mp4"
            return (en_mp4.is_file() and en_mp4.stat().st_size > 0) or (
                zh_mp4.is_file() and zh_mp4.stat().st_size > 0
            )
        if plat == "channels":
            chan_mp4 = base / "video" / "short_video_channels.mp4"
            base_mp4 = base / "video" / "short_video.mp4"
            return (chan_mp4.is_file() and chan_mp4.stat().st_size > 0) or (
                base_mp4.is_file() and base_mp4.stat().st_size > 0
            )
        if plat == "wechat":
            return (base / "wechat" / "cover.png").is_file() and (base / "wechat" / "article.html").is_file()
        if plat == "xiaohongshu":
            return (base / "xiaohongshu" / "cards" / "card_01.png").is_file() or (
                base / "xhs" / "card_01.png"
            ).is_file()
        if plat in ("zhihu", "toutiao"):
            post_json = base / plat / "post.json"
            wx_md = base / "wechat" / "article.md"
            return (post_json.is_file() and post_json.stat().st_size > 0) or (
                wx_md.is_file() and wx_md.stat().st_size > 0
            )
        if plat in ("x", "facebook", "linkedin", "threads", "instagram"):
            post_json = base / plat / "post.json"
            return post_json.is_file() and post_json.stat().st_size > 0
        return False

    def _is_global_platform_locked(self, platform: str) -> bool:
        """Return True if platform is global (e.g. 'x') AND gateway is configured with allow_global_platforms=False."""
        plat = str(platform or "").strip().lower()
        if plat not in GLOBAL_PLATFORMS:
            return False
        snap = self._gateway_config_snapshot()
        if not snap.get("configured"):
            return False
        return self.server.gateway_allow_global_platforms is False

    def _build_enriched_platform_accounts(
        self,
        project_id: str,
        *,
        default_live: dict[str, Any] | None = None,
        probe_matrix: bool = True,
    ) -> dict[str, list[dict[str, Any]]]:
        today_utc = dt.datetime.now(dt.timezone.utc).date().isoformat()
        with ProjectStore(self.cfg.db_path) as store:
            accounts = store.list_platform_accounts(project_id)
            pushed_map: dict[tuple[str, str], int] = {
                (a["platform"], a["account_id"]): store.count_today_pushed_by_account(
                    project_id, a["platform"], a["account_id"], utc_date=today_utc
                )
                for a in accounts
            }

        live_default = (
            default_live
            if isinstance(default_live, dict)
            else probe_unified_browser_login_states(project_id=project_id, timeout_s=1.5)
        )
        default_live_map = live_default.get("platforms") or {}
        default_running = bool(live_default.get("browser_running", False))

        grouped: dict[str, list[dict[str, Any]]] = {
            "xiaohongshu": [],
            "douyin": [],
            "channels": [],
            "wechat": [],
            "zhihu": [],
            "bilibili": [],
            "toutiao": [],
            "x": [],
            "facebook": [],
            "linkedin": [],
            "threads": [],
            "instagram": [],
            "tiktok": [],
        }
        isolated_plats = set(GLOBAL_PLATFORMS) | set(EXTRA_DOMESTIC_PLATFORMS)
        probe_targets: list[tuple[str, str, str]] = []
        for acc in accounts:
            plat = str(acc["platform"])
            aid = str(acc["account_id"])
            if probe_matrix and not (aid == "default" and plat not in isolated_plats):
                probe_targets.append((plat, aid, resolve_account_cdp_url(project_id, plat, aid)))

        probed_results: dict[tuple[str, str], dict[str, Any]] = {}
        if probe_targets:
            max_workers = min(12, len(probe_targets))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                fut_map = {
                    pool.submit(probe_account_login_state, cdp_url, plat, 1.5): (plat, aid)
                    for plat, aid, cdp_url in probe_targets
                }
                for fut, key in fut_map.items():
                    try:
                        probed_results[key] = fut.result()
                    except Exception:
                        probed_results[key] = {"browser_running": False, "state": "browser_closed", "logged_in": False, "label": "浏览器未启动"}

        for acc in accounts:
            plat = str(acc["platform"])
            aid = str(acc["account_id"])
            port = resolve_account_cdp_port(project_id, plat, aid)
            cdp_url = resolve_account_cdp_url(project_id, plat, aid)
            prof_dir = str(
                get_account_profile_dir(project_id, plat, aid, profile_root=self.cfg.profile_root)
            )
            if aid == "default" and plat not in isolated_plats:
                info = default_live_map.get(plat) or {
                    "state": "browser_closed" if not default_running else "tab_missing",
                    "logged_in": False,
                    "label": "浏览器未启动" if not default_running else "未打开标签",
                }
                login_state = str(info.get("state") or "browser_closed")
                logged_in = bool(info.get("logged_in", False)) if default_running else False
                login_label = str(info.get("label") or ("在线已登录" if logged_in else "浏览器未启动"))
            elif probe_matrix:
                sub_info = probed_results.get((plat, aid)) or {}
                sub_running = bool(sub_info.get("browser_running", False))
                login_state = str(sub_info.get("state") or ("browser_closed" if not sub_running else "tab_missing"))
                logged_in = bool(sub_info.get("logged_in", False)) if sub_running else False
                login_label = str(sub_info.get("label") or ("在线已登录" if logged_in else "浏览器未启动"))
            else:
                login_state = "browser_closed"
                logged_in = False
                login_label = "未检测"

            enriched = {
                **acc,
                "cdp_port": port,
                "cdp_url": cdp_url,
                "profile_dir": prof_dir,
                "today_pushed": pushed_map.get((plat, aid), 0),
                "login_state": login_state,
                "logged_in": logged_in,
                "login_label": login_label,
            }
            grouped.setdefault(plat, []).append(enriched)
        return grouped

    def _handle_list_project_accounts(self, project_id: str) -> None:
        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
        grouped = self._build_enriched_platform_accounts(project_id, probe_matrix=True)
        flat = [item for plist in grouped.values() for item in plist]
        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "project_id": project_id,
                "accounts_by_platform": grouped,
                "accounts": flat,
            },
            HTTPStatus.OK,
        )

    def _handle_add_project_account(self, project_id: str, body: dict[str, Any]) -> None:
        platform = str(body.get("platform") or "").strip().lower()
        display_name = str(body.get("display_name") or body.get("name") or "").strip()
        raw_aid = body.get("account_id")
        account_id = str(raw_aid).strip().lower() if raw_aid is not None and str(raw_aid).strip() else None
        raw_lim = body.get("daily_limit")
        daily_limit: int | None = None
        if raw_lim is not None and str(raw_lim).strip() != "":
            try:
                if isinstance(raw_lim, bool):
                    raise ValueError("invalid bool")
                daily_limit = int(raw_lim)
            except (TypeError, ValueError):
                self._send_json({"error": "daily_limit 必须为整数"}, HTTPStatus.BAD_REQUEST)
                return
        raw_bp = body.get("browser_profile")
        browser_profile = str(raw_bp).strip() if raw_bp is not None else ""
        try:
            with ProjectStore(self.cfg.db_path) as store:
                created = store.add_platform_account(
                    project_id,
                    platform,
                    display_name,
                    daily_limit=daily_limit,
                    account_id=account_id,
                    browser_profile=browser_profile,
                )
        except KeyError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            return
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        port = resolve_account_cdp_port(project_id, created["platform"], created["account_id"])
        cdp_url = resolve_account_cdp_url(project_id, created["platform"], created["account_id"])
        prof_dir = str(
            get_account_profile_dir(
                project_id,
                created["platform"],
                created["account_id"],
                profile_root=self.cfg.profile_root,
            )
        )
        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "account": {
                    **created,
                    "cdp_port": port,
                    "cdp_url": cdp_url,
                    "profile_dir": prof_dir,
                    "today_pushed": 0,
                    "login_state": "browser_closed",
                    "logged_in": False,
                    "login_label": "浏览器未启动",
                },
            },
            HTTPStatus.CREATED,
        )

    def _handle_update_project_account(
        self,
        project_id: str,
        platform: str,
        account_id: str,
        body: dict[str, Any],
    ) -> None:
        display_name = str(body["display_name"]).strip() if "display_name" in body and body["display_name"] is not None else None
        enabled = bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else None
        browser_profile = (
            str(body["browser_profile"]).strip()
            if "browser_profile" in body and body["browser_profile"] is not None
            else None
        )
        daily_limit: int | None = None
        if "daily_limit" in body and body["daily_limit"] is not None:
            try:
                if isinstance(body["daily_limit"], bool):
                    raise ValueError("invalid bool")
                daily_limit = int(body["daily_limit"])
            except (TypeError, ValueError):
                self._send_json({"error": "daily_limit 必须为整数"}, HTTPStatus.BAD_REQUEST)
                return
        try:
            with ProjectStore(self.cfg.db_path) as store:
                updated = store.update_platform_account(
                    project_id,
                    platform,
                    account_id,
                    display_name=display_name,
                    daily_limit=daily_limit,
                    enabled=enabled,
                    browser_profile=browser_profile,
                )
        except KeyError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            return
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json({"ok": True, "account": updated}, HTTPStatus.OK)

    def _handle_delete_project_account(self, project_id: str, platform: str, account_id: str) -> None:
        try:
            with ProjectStore(self.cfg.db_path) as store:
                if not store.get_project(project_id):
                    self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                    return
                deleted = store.delete_platform_account(project_id, platform, account_id)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        if not deleted:
            self._send_json({"error": f"Account not found: {platform}/{account_id}"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json(
            {"ok": True, "deleted": True, "platform": platform, "account_id": account_id},
            HTTPStatus.OK,
        )

    def _handle_account_open_browser(
        self,
        project_id: str,
        platform: str,
        account_id: str,
        body: dict[str, Any],
    ) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if self._is_global_platform_locked(platform):
            self._send_json(
                {
                    "code": "global_platform_locked",
                    "error": "海外平台（X / Facebook / LinkedIn / Threads / Instagram / TikTok）需升级至「矩阵出海版」或「工作室旗舰版」解锁",
                },
                HTTPStatus.FORBIDDEN,
            )
            return
        target_bp = ""
        with ProjectStore(self.cfg.db_path) as store:
            if not store.get_project(project_id):
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            accounts = store.list_platform_accounts(project_id, platform)
            matched = next((a for a in accounts if a["account_id"] == account_id), None)
            if matched is None:
                self._send_json(
                    {"error": f"Account not found: {platform}/{account_id}"},
                    HTTPStatus.NOT_FOUND,
                )
                return
            target_bp = str(matched.get("browser_profile") or "").strip()
        dry_run = bool(body.get("dry_run", False))
        if target_bp:
            creator_url = PLATFORM_CREATOR_URLS.get(platform.lower(), "")
            lres = launch_normal_browser_profile(
                target_bp,
                creator_url,
                clean_profiles_root=self.cfg.db_path.parent / "clean_profiles",
                dry_run=dry_run,
            )
            self._send_json(
                {
                    **lres,
                    "platform": platform,
                    "account_id": account_id,
                    "creator_url": creator_url,
                    "zero_automation": True,
                },
                HTTPStatus.OK if lres.get("ok") else HTTPStatus.BAD_GATEWAY,
            )
            return
        try:
            res = ensure_account_browser(
                project_id,
                platform,
                account_id,
                profile_root=self.cfg.profile_root,
                dry_run=dry_run,
            )
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_GATEWAY)

    @staticmethod
    def _plain_text_to_paragraphs_html(text: str) -> str:
        """Convert plain multi-paragraph text into clean semantic HTML preserving every line break and blank line."""
        raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not raw:
            return ""
        chunks: list[str] = []
        for line in raw.split("\n"):
            escaped = (
                line.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            if escaped.strip():
                chunks.append(f"<p>{escaped}</p>")
            else:
                chunks.append("<p><br></p>")
        return "".join(chunks)

    def _build_safe_handoff_payload(self, draft: dict[str, Any]) -> dict[str, Any]:
        """Build 100% local, zero-automation rich copy + media package for safe manual publishing."""
        plat = str(draft.get("platform") or "").strip().lower()
        title = str(draft.get("title") or "").strip()
        body_text = ""
        body_html = ""
        digest = ""
        tags: list[str] = []
        media_paths: list[Path] = []
        bdir_str = str(draft.get("draft_dir") or "").strip()
        bdir = Path(bdir_str) if bdir_str else None
        if bdir and bdir.is_dir():
            if plat == "wechat":
                mfile = bdir / "wechat" / "meta.json"
                mdfile = bdir / "wechat" / "article.md"
                htmlfile = bdir / "wechat" / "article.html"
                if mfile.is_file():
                    try:
                        meta = json.loads(mfile.read_text(encoding="utf-8"))
                        title = str(meta.get("title") or title).strip()
                        digest = str(meta.get("digest") or "").strip()
                    except ValueError:
                        pass
                if mdfile.is_file():
                    body_text = mdfile.read_text(encoding="utf-8").strip()
                if htmlfile.is_file():
                    try:
                        body_html = htmlfile.read_text(encoding="utf-8").strip()
                    except OSError:
                        body_html = ""
                if not body_html and body_text:
                    try:
                        from card_renderer import markdown_to_wechat_html  # noqa: E402

                        body_html = markdown_to_wechat_html(body_text, title=title, strip_h1=True)
                    except Exception:
                        body_html = self._plain_text_to_paragraphs_html(body_text)
                cov = bdir / "wechat" / "cover.png"
                if cov.is_file():
                    media_paths.append(cov)
            else:
                pfile = bdir / plat / "post.json"
                if pfile.is_file():
                    try:
                        obj = json.loads(pfile.read_text(encoding="utf-8"))
                        title = str(obj.get("title") or title).strip()
                        body_text = str(obj.get("body") or obj.get("caption") or "").strip()
                        raw_tags = obj.get("tags") or []
                        if isinstance(raw_tags, list):
                            tags = [str(t).strip().lstrip("#") for t in raw_tags if str(t).strip()]
                    except ValueError:
                        pass
                elif plat in ("zhihu", "toutiao") and (bdir / "wechat" / "article.md").is_file():
                    body_text = (bdir / "wechat" / "article.md").read_text(encoding="utf-8").strip()
                    htmlfile = bdir / "wechat" / "article.html"
                    if htmlfile.is_file():
                        try:
                            body_html = htmlfile.read_text(encoding="utf-8").strip()
                        except OSError:
                            body_html = ""

                if plat == "xiaohongshu":
                    cards_dir = bdir / "xiaohongshu" / "cards"
                    if cards_dir.is_dir():
                        media_paths.extend(
                            sorted(
                                p for p in cards_dir.iterdir()
                                if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
                            )[:9]
                        )
                    if not media_paths:
                        for cand in (bdir / "wechat" / "cover.png", bdir / "wechat" / "cover_raw.png"):
                            if cand.is_file():
                                media_paths.append(cand)
                                break
                elif plat in ("douyin", "channels", "bilibili"):
                    chan_vid = bdir / "video" / "short_video_channels.mp4"
                    main_vid = bdir / "video" / "short_video.mp4"
                    if plat == "channels" and chan_vid.is_file() and chan_vid.stat().st_size > 0:
                        media_paths.append(chan_vid)
                    elif main_vid.is_file() and main_vid.stat().st_size > 0:
                        media_paths.append(main_vid)
                    cov = bdir / "wechat" / "cover.png"
                    if cov.is_file():
                        media_paths.append(cov)
                elif plat in GLOBAL_PLATFORMS:
                    en_vid = bdir / "video" / "short_video_en.mp4"
                    zh_vid = bdir / "video" / "short_video.mp4"
                    if en_vid.is_file() and en_vid.stat().st_size > 0:
                        media_paths.append(en_vid)
                    elif zh_vid.is_file() and zh_vid.stat().st_size > 0:
                        media_paths.append(zh_vid)
                    ov_cov = self._resolve_overseas_cover_file(bdir, plat)
                    if ov_cov is not None:
                        media_paths.append(ov_cov)
                else:
                    for cand in (bdir / "wechat" / "cover.png", bdir / "wechat" / "cover_raw.png"):
                        if cand.is_file():
                            media_paths.append(cand)
                            break

        if not media_paths and draft.get("cover_path"):
            cp = Path(str(draft["cover_path"]))
            if cp.is_file():
                media_paths.append(cp)

        hashtags_text = " ".join(f"#{t}" for t in tags if t)
        body_with_tags = f"{body_text}\n\n{hashtags_text}".strip() if (body_text and hashtags_text) else (body_text or hashtags_text)
        full_copy_text = f"{title}\n\n{body_with_tags}".strip() if title else body_with_tags
        if not body_html:
            if plat in ("zhihu", "toutiao") and any(tok in body_text for tok in ("## ", "**", "\n> ", "\n- ")):
                try:
                    from card_renderer import markdown_to_wechat_html  # noqa: E402

                    body_html = markdown_to_wechat_html(body_with_tags, title=title, strip_h1=True)
                except Exception:
                    body_html = self._plain_text_to_paragraphs_html(body_with_tags)
            else:
                body_html = self._plain_text_to_paragraphs_html(body_with_tags)

        media_files: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for mp in media_paths:
            try:
                resolved = str(mp.resolve())
            except OSError:
                resolved = str(mp)
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            ext = mp.suffix.lower()
            kind = "video" if ext in (".mp4", ".mov", ".webm") else "image"
            media_files.append(
                {
                    "name": mp.name,
                    "path": resolved,
                    "kind": kind,
                    "size_bytes": mp.stat().st_size if mp.is_file() else 0,
                    "asset_url": f"/api/asset?path={urllib.parse.quote(resolved, safe='')}",
                }
            )

        resolved_bundle_dir = str(bdir.resolve()) if (bdir and bdir.is_dir()) else bdir_str
        media_first_file_path = media_files[0]["path"] if media_files else ""
        video_files = [m for m in media_files if m.get("kind") == "video"]
        image_files = [m for m in media_files if m.get("kind") == "image"]
        if video_files:
            # Video uploads take a single channel-specific MP4 directly (avoid copying the whole video/ folder)
            media_copy_path = video_files[0]["path"]
        elif len(image_files) == 1:
            media_copy_path = image_files[0]["path"]
        elif len(image_files) > 1:
            media_copy_path = str(Path(image_files[0]["path"]).parent)
        else:
            media_copy_path = resolved_bundle_dir

        return {
            "draft_id": int(draft["id"]),
            "platform": plat,
            "title": title,
            "digest": digest,
            "body": body_text,
            "body_html": body_html,
            "tags": tags,
            "hashtags_text": hashtags_text,
            "body_with_tags": body_with_tags,
            "full_copy_text": full_copy_text,
            "bundle_dir": resolved_bundle_dir,
            "media_copy_path": media_copy_path,
            "media_first_file_path": media_first_file_path,
            "media_files": media_files,
            "safety_checklist": [
                "直连国内家庭宽带或手机 4G/5G 流量，务必关闭海外代理（或将平台域名加入代理直连白名单）",
                "优先在手机 App 或日常普通浏览器（无调试端口）中手动粘贴发布，切勿使用自动化连发",
                "若使用了 AI 合成配图/封面，发布前按平台规范主动勾选「AI 生成内容」声明",
                "小红书建议每日 ≤ 1 篇，并保持手机 App 日常正常浏览、点赞、互动的真实活跃画像",
            ],
        }

    def _handle_draft_safe_handoff(self, draft_id: int, body: dict[str, Any]) -> None:
        """Zero-automation manual publish helper: prepares copy/media locally and optionally opens Explorer folder."""
        with ProjectStore(self.cfg.db_path) as store:
            draft = store.get_draft(draft_id)
            if not draft:
                self._send_json({"error": f"Draft not found: {draft_id}"}, HTTPStatus.NOT_FOUND)
                return

        payload = self._build_safe_handoff_payload(draft)
        dry_run = bool(body.get("dry_run", False))
        open_folder = bool(body.get("open_folder", True))
        folder_opened = False
        if open_folder and not dry_run:
            target_file = payload["media_files"][0]["path"] if payload["media_files"] else ""
            target_dir = payload.get("bundle_dir") or ""
            folder_opened = _open_path_in_file_manager(target_dir, select_file=target_file or None)

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "zero_automation": True,
                "dry_run": dry_run,
                "folder_opened": folder_opened,
                **payload,
                "message": (
                    "已整理零自动化安全发布素材包并弹出本地文件夹，请在手机 App 或日常普通浏览器中安全粘贴发布"
                    if folder_opened
                    else "已整理零自动化安全发布素材包（未启动任何自动化浏览器），请复制文案后手动发布"
                ),
            },
            HTTPStatus.OK,
        )

    def _handle_system_version(self) -> None:
        repo_root = self.cfg.repo_root
        is_git = (repo_root / ".git").exists()
        git_commit = ""
        if is_git:
            try:
                proc = subprocess.run(
                    ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if proc.returncode == 0:
                    git_commit = proc.stdout.strip()
            except OSError:
                git_commit = ""
        self._send_json(
            {
                "ok": True,
                "version": CLIENT_VERSION,
                "platform": sys.platform,
                "is_git_repo": is_git,
                "git_commit": git_commit,
                "repo_dir": str(repo_root),
                "extension_dir": str((repo_root / "browser_extension").resolve()),
                "draft_only": DRAFT_ONLY,
            }
        )

    def _handle_system_update(self, body: dict[str, Any]) -> None:
        dry_run = bool(body.get("dry_run", False))
        auto_restart = bool(body.get("auto_restart", True))
        repo_root = self.cfg.repo_root
        is_git = (repo_root / ".git").exists()
        if dry_run:
            self._send_json(
                {
                    "ok": True,
                    "dry_run": True,
                    "version": CLIENT_VERSION,
                    "is_git_repo": is_git,
                    "updated": False,
                    "needs_restart": False,
                    "message": "干跑检查完成：当前客户端支持无损拉取更新（自动保留 .env 与本地数据）",
                }
            )
            return
        if not is_git:
            self._send_json(
                {
                    "ok": False,
                    "error": "当前目录不是 Git 仓库，请把一键安装指令重新发给 WorkBuddy / AI 助手自动更新",
                },
                HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            before = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip()
            pull = subprocess.run(
                ["git", "-C", str(repo_root), "pull", "--ff-only"],
                capture_output=True,
                text=True,
                timeout=35,
                check=False,
            )
            after = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip()
        except Exception as exc:
            self._send_json({"ok": False, "error": f"拉取更新失败: {exc}"}, HTTPStatus.BAD_GATEWAY)
            return

        if pull.returncode != 0:
            err_msg = (pull.stderr or pull.stdout or "git pull failed").strip()[:300]
            self._send_json({"ok": False, "error": f"拉取更新失败（请检查网络或本地修改）: {err_msg}"}, HTTPStatus.BAD_GATEWAY)
            return

        updated = bool(before and after and before != after)
        restarting = False
        if updated and auto_restart:
            port = int(self.server.server_address[1])

            def _delayed_restart() -> None:
                time.sleep(1.0)
                try:
                    if sys.platform.startswith("win"):
                        script = repo_root / "scripts" / "install_and_launch.ps1"
                        if script.is_file():
                            subprocess.Popen(
                                [
                                    "powershell.exe",
                                    "-NoProfile",
                                    "-ExecutionPolicy",
                                    "Bypass",
                                    "-WindowStyle",
                                    "Hidden",
                                    "-File",
                                    str(script),
                                    "-Port",
                                    str(port),
                                    "-SkipBootstrap",
                                    "-NoBrowser",
                                    "-SkipShortcut",
                                    "-SkipAutoStart",
                                    "-Restart",
                                ],
                                cwd=str(repo_root),
                            )
                    else:
                        script_sh = repo_root / "scripts" / "install_and_launch.sh"
                        if script_sh.is_file():
                            subprocess.Popen(
                                [
                                    "/bin/bash",
                                    str(script_sh),
                                    "--port",
                                    str(port),
                                    "--skip-bootstrap",
                                    "--no-browser",
                                    "--skip-shortcut",
                                    "--skip-autostart",
                                    "--restart",
                                ],
                                cwd=str(repo_root),
                            )
                except OSError:
                    pass

            threading.Thread(target=_delayed_restart, daemon=True).start()
            restarting = True

        self._send_json(
            {
                "ok": True,
                "version": CLIENT_VERSION,
                "before_commit": before,
                "after_commit": after,
                "updated": updated,
                "needs_restart": updated,
                "restarting": restarting,
                "message": (
                    f"✅ 已升级到最新版本（{before} → {after}），控制台将在 3 秒内自动热重启，请稍后刷新页面！"
                    if updated
                    else f"✅ 当前已是最新版本（v{CLIENT_VERSION} · {after or 'HEAD'}）"
                ),
            }
        )

    def _handle_onboarding_quick_setup(self, body: dict[str, Any]) -> None:
        """One-step onboarding save: updates project display name + product brief intro/keywords safely."""
        pid = str(body.get("project_id") or "").strip()
        name = str(body.get("name") or "").strip()
        intro = str(body.get("intro") or "").strip()[:2000]
        raw_kws = body.get("keywords")
        keywords = _parse_keyword_tokens(raw_kws, max_items=12) if raw_kws is not None else []
        if not name and not intro:
            self._send_json({"error": "请填写你的项目名称或产品介绍"}, HTTPStatus.BAD_REQUEST)
            return

        with ProjectStore(self.cfg.db_path) as store:
            projects = store.list_projects()
            target_proj = store.get_project(pid) if pid else (projects[0] if projects else None)
            if not target_proj:
                self._send_json({"error": f"Project not found: {pid}"}, HTTPStatus.NOT_FOUND)
                return
            resolved_pid = str(target_proj["project_id"])
            existing_brief = target_proj.get("product_brief")
            merged_brief: dict[str, Any] = dict(existing_brief) if isinstance(existing_brief, dict) else {}
            if intro:
                merged_brief["intro"] = intro
                first_seg = re.split(r"[。！？\n]", intro, maxsplit=1)[0].strip()
                merged_brief["positioning"] = (first_seg or intro)[:120]
            if keywords:
                merged_brief["keywords"] = keywords
            merged_brief["onboarding_completed"] = True
            updated = store.update_project(
                resolved_pid,
                name=name if name else None,
                product_brief=merged_brief,
            )

        self._send_json(
            {
                "ok": True,
                "project": updated,
                "message": "✅ 品牌资料已保存，今日热点与 13 平台 AI 写作将自动贴合你的产品！",
            }
        )

    def _handle_suggest_project_keywords(self, body: dict[str, Any]) -> None:
        """AI-generate 6~8 hot-trend search keywords from project name & intro (with offline fallback)."""
        name = str(body.get("name") or "").strip()
        intro = str(body.get("intro") or "").strip()[:2000]
        pid = str(body.get("project_id") or "").strip()
        dry_run = bool(body.get("dry_run", False))

        if (not name or not intro) and pid:
            with ProjectStore(self.cfg.db_path) as store:
                proj = store.get_project(pid)
                if proj:
                    if not name:
                        name = str(proj.get("name") or "").strip()
                    if not intro:
                        brief = proj.get("product_brief") if isinstance(proj.get("product_brief"), dict) else {}
                        intro = str(brief.get("intro") or brief.get("positioning") or "").strip()

        if not name and not intro:
            self._send_json(
                {"error": "请先填写项目名称或项目简介，AI 才能为你提炼精准关键词"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        kws, source = suggest_project_keywords_with_ai(name, intro, dry_run=dry_run)
        self._send_json(
            {
                "ok": True,
                "keywords": kws,
                "keywords_text": "、".join(kws),
                "source": source,
                "message": (
                    f"✨ AI 已根据你的项目介绍生成 {len(kws)} 个精准关键词"
                    if source == "ai"
                    else f"✨ 已从你的项目介绍智能提炼 {len(kws)} 个关键词（离线提取）"
                ),
            }
        )

    def _handle_extension_status(self) -> None:
        """Fast local bridge healthcheck for Chrome/Edge companion extension (zero CDP/browser probes)."""
        ext_dir = (self.cfg.repo_root / "browser_extension").resolve()
        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "assist_fill_only": True,
                "never_auto_publish": True,
                "extension_dir": str(ext_dir),
                "extension_installed_files": bool((ext_dir / "manifest.json").is_file()),
                "creator_urls": dict(PLATFORM_CREATOR_URLS),
            },
            HTTPStatus.OK,
        )

    def _handle_extension_drafts(self, query: dict[str, list[str]]) -> None:
        """Fast local pending-draft feed for Chrome/Edge companion extension (zero CDP/Playwright)."""
        req_pid = (query.get("project_id") or [""])[0].strip()
        req_platform = (query.get("platform") or [""])[0].strip().lower()
        raw_limit = (query.get("limit") or ["30"])[0].strip()
        try:
            limit = max(1, min(100, int(raw_limit)))
        except ValueError:
            limit = 30

        today_str = dt.date.today().isoformat()
        with ProjectStore(self.cfg.db_path) as store:
            all_projects = store.list_projects()
            projects_summary = [
                {
                    "project_id": str(p.get("project_id") or ""),
                    "name": str(p.get("name") or p.get("project_id") or ""),
                    "account_group": str(p.get("account_group") or ""),
                }
                for p in all_projects
            ]
            if req_pid:
                if not store.get_project(req_pid):
                    self._send_json({"error": f"Project not found: {req_pid}"}, HTTPStatus.NOT_FOUND)
                    return
                active_pid = req_pid
            else:
                active_pid = str(all_projects[0]["project_id"]) if all_projects else ""

            if active_pid:
                daily_limits = store.get_daily_publish_limits(active_pid)
                today_pushed_counts = store.count_today_pushed_by_platform(
                    active_pid, today_str=today_str
                )
                raw_drafts = store.list_drafts(active_pid, limit=max(limit * 5, 300))
            else:
                daily_limits = {}
                today_pushed_counts = {}
                raw_drafts = []

        pending_drafts = [
            d
            for d in raw_drafts
            if str(d.get("status") or "").strip().lower() in EXTENSION_PENDING_DRAFT_STATUSES
        ]
        pending_drafts.sort(
            key=lambda d: (
                str(d.get("updated_at") or d.get("created_at") or ""),
                int(d.get("id") or 0),
            ),
            reverse=True,
        )

        platform_counts: dict[str, int] = {}
        for d in pending_drafts:
            pk = str(d.get("platform") or "").strip().lower()
            if pk:
                platform_counts[pk] = platform_counts.get(pk, 0) + 1

        if req_platform and req_platform != "all":
            filtered_drafts = [
                d
                for d in pending_drafts
                if str(d.get("platform") or "").strip().lower() == req_platform
            ]
        else:
            filtered_drafts = pending_drafts

        items: list[dict[str, Any]] = []
        for d in filtered_drafts[:limit]:
            handoff = self._build_safe_handoff_payload(d)
            plat_key = str(d.get("platform") or "").strip().lower()
            ddir = str(d.get("draft_dir") or "").strip()
            media_ready = self._is_draft_media_ready(plat_key, ddir)
            en_mp4_path = Path(ddir) / "video" / "short_video_en.mp4" if ddir else None
            has_english_video = bool(
                en_mp4_path and en_mp4_path.is_file() and en_mp4_path.stat().st_size > 0
            )
            digest_text = ""
            if plat_key == "wechat" and ddir:
                mfile = Path(ddir) / "wechat" / "meta.json"
                if mfile.is_file():
                    try:
                        meta_obj = json.loads(mfile.read_text(encoding="utf-8"))
                        digest_text = str(meta_obj.get("digest") or "").strip()
                    except (OSError, ValueError):
                        digest_text = ""
            items.append(
                {
                    "id": int(d["id"]),
                    "draft_id": int(d["id"]),
                    "project_id": active_pid,
                    "platform": plat_key,
                    "status": str(d.get("status") or ""),
                    "source_type": str(d.get("source_type") or ""),
                    "created_at": str(d.get("created_at") or ""),
                    "updated_at": str(d.get("updated_at") or ""),
                    "title": handoff["title"],
                    "body": handoff["body"],
                    "body_html": handoff["body_html"],
                    "digest": digest_text or handoff.get("digest", ""),
                    "tags": handoff["tags"],
                    "hashtags_text": handoff["hashtags_text"],
                    "body_with_tags": handoff["body_with_tags"],
                    "full_copy_text": handoff["full_copy_text"],
                    "bundle_dir": handoff["bundle_dir"],
                    "media_copy_path": handoff["media_copy_path"],
                    "media_first_file_path": handoff["media_first_file_path"],
                    "media_files": handoff["media_files"],
                    "media_ready": media_ready,
                    "has_english_video": has_english_video,
                    "today_pushed": int(today_pushed_counts.get(plat_key, 0)),
                    "daily_limit": int(daily_limits.get(plat_key, 1)),
                }
            )

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "assist_fill_only": True,
                "never_auto_publish": True,
                "project_id": active_pid,
                "platform": req_platform or "all",
                "projects": projects_summary,
                "daily_limits": daily_limits,
                "today_pushed_counts": today_pushed_counts,
                "platform_counts": platform_counts,
                "total_pending": len(pending_drafts),
                "drafts": items,
            },
            HTTPStatus.OK,
        )

    def _handle_extension_open_folder(self, body: dict[str, Any]) -> None:
        """Open local browser_extension folder in Windows Explorer for quick MV3 sideloading."""
        ext_dir = (self.cfg.repo_root / "browser_extension").resolve()
        dry_run = bool(body.get("dry_run", False))
        exists = ext_dir.is_dir()
        if not exists:
            self._send_json(
                {
                    "ok": False,
                    "error": f"browser_extension directory not found: {ext_dir}",
                    "extension_dir": str(ext_dir),
                    "exists": False,
                    "folder_opened": False,
                },
                HTTPStatus.NOT_FOUND,
            )
            return

        folder_opened = False
        if not dry_run:
            folder_opened = _open_path_in_file_manager(ext_dir)

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "assist_fill_only": True,
                "dry_run": dry_run,
                "exists": exists,
                "extension_dir": str(ext_dir),
                "folder_opened": folder_opened,
                "message": (
                    "已打开 browser_extension 插件目录，请在 Edge / Chrome 扩展管理页点击「加载解压缩的扩展」选中该目录"
                    if folder_opened
                    else (
                        "干跑校验通过，未弹出本地资源管理器"
                        if dry_run
                        else "已返回 browser_extension 目录路径，请前往浏览器扩展管理页加载该目录"
                    )
                ),
            },
            HTTPStatus.OK,
        )

    def _resolve_handoff_account_quota(
        self,
        store: ProjectStore,
        project_id: str,
        plat_key: str,
        req_account_id: str = "",
        *,
        strict_account: bool = False,
    ) -> tuple[str, str, int, int]:
        """Resolve (account_id, display_name, today_pushed, daily_limit) for zero-automation handoff."""
        clean_req = str(req_account_id or "").strip().lower()
        daily_limits = store.get_daily_publish_limits(project_id)
        try:
            plat_accounts = store.list_platform_accounts(project_id, plat_key)
        except ValueError:
            plat_accounts = []

        if plat_accounts:
            acct_pushed = {
                a["account_id"]: store.count_today_pushed_by_account(
                    project_id, plat_key, a["account_id"]
                )
                for a in plat_accounts
            }
            selected_account: dict[str, Any] | None = None
            if clean_req:
                selected_account = next(
                    (a for a in plat_accounts if a["account_id"] == clean_req),
                    None,
                )
                if selected_account is None and strict_account:
                    raise ValueError(f"账号不存在: {plat_key}/{clean_req}")
            if selected_account is None:
                enabled_accts = [a for a in plat_accounts if a.get("enabled", True)]
                selected_account = next(
                    (
                        a
                        for a in enabled_accts
                        if acct_pushed.get(a["account_id"], 0) < int(a.get("daily_limit", 1))
                    ),
                    None,
                ) or next(
                    (a for a in plat_accounts if a["account_id"] == "default"),
                    plat_accounts[0],
                )
            aid = str(selected_account["account_id"])
            display_name = str(selected_account.get("display_name") or aid)
            today_pushed = int(acct_pushed.get(aid, 0))
            daily_limit = int(
                selected_account.get("daily_limit", daily_limits.get(plat_key, 2))
            )
            return aid, display_name, today_pushed, daily_limit

        aid = clean_req or "default"
        today_pushed = int(store.count_today_pushed_by_account(project_id, plat_key, aid))
        daily_limit = int(daily_limits.get(plat_key, 2))
        return aid, aid, today_pushed, daily_limit

    def _find_next_pending_handoff_draft(
        self,
        store: ProjectStore,
        project_id: str,
        plat_key: str,
        *,
        exclude_draft_id: int,
    ) -> dict[str, Any] | None:
        raw_drafts = store.list_drafts(project_id, limit=300)
        candidates = [
            d
            for d in raw_drafts
            if int(d.get("id") or 0) != exclude_draft_id
            and str(d.get("platform") or "").strip().lower() == plat_key
            and str(d.get("status") or "").strip().lower() in EXTENSION_PENDING_DRAFT_STATUSES
        ]
        if not candidates:
            return None
        candidates.sort(
            key=lambda d: (
                str(d.get("updated_at") or d.get("created_at") or ""),
                int(d.get("id") or 0),
            ),
            reverse=True,
        )
        return candidates[0]

    def _summarize_next_handoff_draft(
        self, draft: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if not draft:
            return None
        plat_key = str(draft.get("platform") or "").strip().lower()
        ddir = str(draft.get("draft_dir") or "").strip()
        return {
            "id": int(draft["id"]),
            "draft_id": int(draft["id"]),
            "title": str(draft.get("title") or "").strip(),
            "media_ready": self._is_draft_media_ready(plat_key, ddir),
        }

    def _build_active_handoff_view(
        self,
        draft: dict[str, Any],
        *,
        project_id: str,
        account_id: str,
        account_name: str = "",
        browser_profile: str = "",
        today_pushed: int,
        daily_limit: int,
    ) -> dict[str, Any]:
        payload = self._build_safe_handoff_payload(draft)
        plat_key = str(draft.get("platform") or "").strip().lower()
        ddir = str(draft.get("draft_dir") or "").strip()
        digest_text = ""
        if plat_key == "wechat" and ddir:
            mfile = Path(ddir) / "wechat" / "meta.json"
            if mfile.is_file():
                try:
                    meta_obj = json.loads(mfile.read_text(encoding="utf-8"))
                    digest_text = str(meta_obj.get("digest") or "").strip()
                except (OSError, ValueError):
                    digest_text = ""
        creator_url = PLATFORM_CREATOR_URLS.get(plat_key, "")
        if plat_key == "xiaohongshu":
            mfiles = payload.get("media_files") or []
            has_video = any(m.get("kind") == "video" for m in mfiles)
            has_image = any(m.get("kind") == "image" for m in mfiles)
            creator_url = (
                "https://creator.xiaohongshu.com/publish/publish?target=video"
                if (has_video and not has_image)
                else "https://creator.xiaohongshu.com/publish/publish?target=image"
            )
        return {
            **payload,
            "id": int(draft["id"]),
            "digest": digest_text,
            "media_ready": self._is_draft_media_ready(plat_key, ddir),
            "creator_url": creator_url,
            "project_id": project_id,
            "account_id": account_id,
            "account_name": account_name or account_id,
            "browser_profile": browser_profile,
            "today_pushed": int(today_pushed),
            "daily_limit": int(daily_limit),
            "remaining_today": max(0, int(daily_limit) - int(today_pushed)),
        }

    def _handle_extension_start_handoff(self, body: dict[str, Any]) -> None:
        """Start 2-step zero-automation handoff: register 15m TTL handoff and open creator tab in normal browser."""
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        try:
            draft_id = int(body.get("draft_id") or 0)
        except (TypeError, ValueError):
            draft_id = 0
        if draft_id <= 0:
            self._send_json({"error": "Missing or invalid draft_id"}, HTTPStatus.BAD_REQUEST)
            return

        req_account_id = str(body.get("account_id") or "").strip().lower()
        open_browser = bool(body.get("open_browser", True))
        open_folder = bool(body.get("open_folder", False))
        force = bool(body.get("force", False))
        dry_run = bool(body.get("dry_run", False))

        target_browser_profile = ""
        with ProjectStore(self.cfg.db_path) as store:
            draft = store.get_draft(draft_id)
            if not draft:
                self._send_json({"error": f"Draft not found: {draft_id}"}, HTTPStatus.NOT_FOUND)
                return
            pid = str(draft.get("project_id") or "").strip()
            plat = str(draft.get("platform") or "").strip().lower()
            try:
                aid, acct_display_name, today_pushed, daily_limit = (
                    self._resolve_handoff_account_quota(
                        store,
                        pid,
                        plat,
                        req_account_id,
                        strict_account=bool(req_account_id),
                    )
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            try:
                plat_accts = store.list_platform_accounts(pid, plat)
                matched_acct = next((a for a in plat_accts if a["account_id"] == aid), None)
                if matched_acct:
                    target_browser_profile = str(matched_acct.get("browser_profile") or "").strip()
            except ValueError:
                target_browser_profile = ""

        if not dry_run and not force and today_pushed >= daily_limit:
            self._send_json(
                {
                    "ok": False,
                    "error": f"账号「{acct_display_name}」已达今日发布上限（{today_pushed}/{daily_limit}），请切换其他矩阵账号或在「⚙️ 平台管理」调高上限",
                    "code": "daily_limit_reached",
                    "account_id": aid,
                    "today_count": today_pushed,
                    "today_pushed": today_pushed,
                    "daily_limit": daily_limit,
                },
                HTTPStatus.CONFLICT,
            )
            return

        now = time.time()
        with self.server.generating_lock:
            self.server.active_handoff = {
                "draft_id": draft_id,
                "platform": plat,
                "project_id": pid,
                "account_id": aid,
                "created_at": now,
                "expires_at": now + HANDOFF_TTL_SECONDS,
            }

        payload = self._build_safe_handoff_payload(draft)
        creator_url = PLATFORM_CREATOR_URLS.get(plat, "")
        if plat == "xiaohongshu":
            mfiles = payload.get("media_files") or []
            has_video = any(m.get("kind") == "video" for m in mfiles)
            has_image = any(m.get("kind") == "image" for m in mfiles)
            if has_video and not has_image:
                creator_url = "https://creator.xiaohongshu.com/publish/publish?target=video"
            else:
                creator_url = "https://creator.xiaohongshu.com/publish/publish?target=image"
        browser_opened = False
        launched_dedicated_browser = False
        browser_launch_preview: list[str] = []
        if open_browser and creator_url:
            if target_browser_profile:
                lres = launch_normal_browser_profile(
                    target_browser_profile,
                    creator_url,
                    clean_profiles_root=self.cfg.db_path.parent / "clean_profiles",
                    dry_run=dry_run,
                )
                browser_opened = bool(lres.get("launched"))
                launched_dedicated_browser = bool(lres.get("launched") or (dry_run and lres.get("ok")))
                browser_launch_preview = list(lres.get("command_preview") or [])
            elif not dry_run:
                try:
                    browser_opened = bool(webbrowser.open_new_tab(creator_url))
                except Exception:
                    browser_opened = False

        folder_opened = False
        if open_folder and not dry_run:
            target_file = payload["media_files"][0]["path"] if payload["media_files"] else ""
            target_dir = payload.get("bundle_dir") or ""
            folder_opened = _open_path_in_file_manager(target_dir, select_file=target_file or None)

        self._send_json(
            {
                "ok": True,
                "zero_automation": True,
                "draft_only": DRAFT_ONLY,
                "assist_fill_only": True,
                "never_auto_publish": True,
                "dry_run": dry_run,
                "browser_opened": browser_opened,
                "launched_dedicated_browser": launched_dedicated_browser,
                "browser_profile": target_browser_profile,
                "browser_launch_preview": browser_launch_preview,
                "folder_opened": folder_opened,
                "creator_url": creator_url,
                "handoff_ttl_seconds": HANDOFF_TTL_SECONDS,
                "project_id": pid,
                "account_id": aid,
                "account_name": acct_display_name,
                "today_pushed": today_pushed,
                "daily_limit": daily_limit,
                "remaining_today": max(0, daily_limit - today_pushed),
                **payload,
            },
            HTTPStatus.OK,
        )

    def _handle_extension_active_handoff(self, query: dict[str, list[str]]) -> None:
        """Return currently active 2-step handoff payload when platform matches and TTL has not expired."""
        req_platform = (query.get("platform") or [""])[0].strip().lower()
        now = time.time()
        with self.server.generating_lock:
            active = dict(self.server.active_handoff) if self.server.active_handoff else None
            if active is not None and now >= float(active.get("expires_at") or 0):
                self.server.active_handoff = None
                active = None

        if active is None:
            self._send_json({"ok": True, "active": False, "handoff": None}, HTTPStatus.OK)
            return

        draft_id = int(active.get("draft_id") or 0)
        with ProjectStore(self.cfg.db_path) as store:
            draft = store.get_draft(draft_id) if draft_id > 0 else None
            if (
                not draft
                or str(draft.get("status") or "").strip().lower() in ("published", "skipped")
            ):
                with self.server.generating_lock:
                    if (
                        self.server.active_handoff
                        and int(self.server.active_handoff.get("draft_id") or 0) == draft_id
                    ):
                        self.server.active_handoff = None
                self._send_json({"ok": True, "active": False, "handoff": None}, HTTPStatus.OK)
                return

            plat = str(draft.get("platform") or active.get("platform") or "").strip().lower()
            if req_platform and req_platform != plat:
                self._send_json(
                    {
                        "ok": True,
                        "active": False,
                        "handoff": None,
                        "mismatch_platform": plat,
                    },
                    HTTPStatus.OK,
                )
                return

            pid = str(draft.get("project_id") or active.get("project_id") or "").strip()
            aid, acct_dn, today_pushed, daily_limit = self._resolve_handoff_account_quota(
                store,
                pid,
                plat,
                str(active.get("account_id") or ""),
                strict_account=False,
            )
            acct_bp = ""
            try:
                matched_a = next(
                    (a for a in store.list_platform_accounts(pid, plat) if a["account_id"] == aid),
                    None,
                )
                if matched_a:
                    acct_bp = str(matched_a.get("browser_profile") or "").strip()
            except ValueError:
                acct_bp = ""
            next_draft_summary: dict[str, Any] | None = None
            if today_pushed + 1 < daily_limit:
                next_rec = self._find_next_pending_handoff_draft(
                    store,
                    pid,
                    plat,
                    exclude_draft_id=draft_id,
                )
                next_draft_summary = self._summarize_next_handoff_draft(next_rec)

        handoff_view = self._build_active_handoff_view(
            draft,
            project_id=pid,
            account_id=aid,
            account_name=acct_dn,
            browser_profile=acct_bp,
            today_pushed=today_pushed,
            daily_limit=daily_limit,
        )
        handoff_view["expires_at"] = active.get("expires_at")
        self._send_json(
            {
                "ok": True,
                "active": True,
                "zero_automation": True,
                "draft_only": DRAFT_ONLY,
                "assist_fill_only": True,
                "never_auto_publish": True,
                "handoff": handoff_view,
                "next_draft": next_draft_summary,
            },
            HTTPStatus.OK,
        )

    def _handle_extension_clear_handoff(self) -> None:
        """Clear any active handoff session so the creator overlay stays invisible."""
        with self.server.generating_lock:
            self.server.active_handoff = None
        self._send_json({"ok": True, "cleared": True}, HTTPStatus.OK)

    def _handle_extension_complete_handoff(self, body: dict[str, Any]) -> None:
        """Mark handoff draft published, clear active handoff, and optionally switch to next pending draft."""
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        try:
            draft_id = int(body.get("draft_id") or 0)
        except (TypeError, ValueError):
            draft_id = 0
        if draft_id <= 0:
            self._send_json({"error": "Missing or invalid draft_id"}, HTTPStatus.BAD_REQUEST)
            return

        switch_next = bool(body.get("switch_next", False))
        req_account_id = str(body.get("account_id") or "").strip().lower()

        with self.server.generating_lock:
            prev_active = (
                dict(self.server.active_handoff) if self.server.active_handoff else None
            )
            self.server.active_handoff = None

        with ProjectStore(self.cfg.db_path) as store:
            draft = store.get_draft(draft_id)
            if not draft:
                self._send_json({"error": f"Draft not found: {draft_id}"}, HTTPStatus.NOT_FOUND)
                return

            pid = str(draft.get("project_id") or "").strip()
            plat = str(draft.get("platform") or "").strip().lower()
            resolved_aid = (
                req_account_id
                or (
                    str(prev_active.get("account_id") or "").strip().lower()
                    if prev_active and int(prev_active.get("draft_id") or 0) == draft_id
                    else ""
                )
                or str(draft.get("published_account_id") or "").strip().lower()
                or "default"
            )

            if str(draft.get("status") or "").strip().lower() != "published":
                store.update_draft_status(
                    draft_id,
                    "published",
                    published_account_id=resolved_aid,
                )

            aid, _dn, today_pushed, daily_limit = self._resolve_handoff_account_quota(
                store,
                pid,
                plat,
                resolved_aid,
                strict_account=False,
            )

            next_rec: dict[str, Any] | None = None
            if today_pushed < daily_limit:
                next_rec = self._find_next_pending_handoff_draft(
                    store,
                    pid,
                    plat,
                    exclude_draft_id=draft_id,
                )
            next_summary = self._summarize_next_handoff_draft(next_rec)

            next_handoff_view: dict[str, Any] | None = None
            switched_next = False
            if switch_next and next_rec is not None:
                now = time.time()
                next_id = int(next_rec["id"])
                with self.server.generating_lock:
                    self.server.active_handoff = {
                        "draft_id": next_id,
                        "platform": plat,
                        "project_id": pid,
                        "account_id": aid,
                        "created_at": now,
                        "expires_at": now + HANDOFF_TTL_SECONDS,
                    }
                next_handoff_view = self._build_active_handoff_view(
                    next_rec,
                    project_id=pid,
                    account_id=aid,
                    account_name=_dn,
                    today_pushed=today_pushed,
                    daily_limit=daily_limit,
                )
                next_handoff_view["expires_at"] = now + HANDOFF_TTL_SECONDS
                switched_next = True
                # Check whether another draft remains after the switched draft
                after_next_summary: dict[str, Any] | None = None
                if today_pushed + 1 < daily_limit:
                    after_rec = self._find_next_pending_handoff_draft(
                        store,
                        pid,
                        plat,
                        exclude_draft_id=next_id,
                    )
                    after_next_summary = self._summarize_next_handoff_draft(after_rec)
                self._send_json(
                    {
                        "ok": True,
                        "zero_automation": True,
                        "draft_only": DRAFT_ONLY,
                        "assist_fill_only": True,
                        "never_auto_publish": True,
                        "published": True,
                        "draft_id": draft_id,
                        "switched_next": switched_next,
                        "has_next": True,
                        "next_draft": after_next_summary,
                        "handoff": next_handoff_view,
                        "today_pushed": today_pushed,
                        "daily_limit": daily_limit,
                        "remaining_today": max(0, daily_limit - today_pushed),
                    },
                    HTTPStatus.OK,
                )
                return

        self._send_json(
            {
                "ok": True,
                "zero_automation": True,
                "draft_only": DRAFT_ONLY,
                "assist_fill_only": True,
                "never_auto_publish": True,
                "published": True,
                "draft_id": draft_id,
                "switched_next": False,
                "has_next": bool(next_summary is not None),
                "next_draft": next_summary,
                "handoff": None,
                "today_pushed": today_pushed,
                "daily_limit": daily_limit,
                "remaining_today": max(0, daily_limit - today_pushed),
            },
            HTTPStatus.OK,
        )

    def _handle_draft_open_for_publish(self, draft_id: int, body: dict[str, Any]) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if not self.cfg.read_switch():
            self._send_json(
                {"error": "软开关已暂停 (config/enabled=0)，已拦截打开去发布操作"},
                HTTPStatus.CONFLICT,
            )
            return

        with ProjectStore(self.cfg.db_path) as store:
            draft = store.get_draft(draft_id)
            if not draft:
                self._send_json({"error": f"Draft not found: {draft_id}"}, HTTPStatus.NOT_FOUND)
                return
            force = bool(body.get("force", False))
            if draft["status"] in ("published", "in_draft_box") and not force:
                self._send_json(
                    {
                        "error": f"禁止重复发布/重推：该草稿当前已处于 {draft['status']} 状态",
                        "code": "duplicate_blocked",
                        "status": draft["status"],
                    },
                    HTTPStatus.CONFLICT,
                )
                return
            project = store.get_project(draft["project_id"])
            if not project:
                self._send_json(
                    {"error": f"Project not found: {draft['project_id']}"},
                    HTTPStatus.NOT_FOUND,
                )
                return
            plat_key = str(draft.get("platform") or "").strip().lower()
            if self._is_global_platform_locked(plat_key):
                self._send_json(
                    {
                        "code": "global_platform_locked",
                        "error": "海外平台（X / Facebook / LinkedIn / Threads / Instagram / TikTok）需升级至「矩阵出海版」或「工作室旗舰版」解锁",
                    },
                    HTTPStatus.FORBIDDEN,
                )
                return
            saved_trends = store.list_saved_hot_trends(draft["project_id"])
            daily_limits = store.get_daily_publish_limits(draft["project_id"])
            plat_accounts = store.list_platform_accounts(draft["project_id"], plat_key)
            acct_pushed = {
                a["account_id"]: store.count_today_pushed_by_account(
                    draft["project_id"], plat_key, a["account_id"]
                )
                for a in plat_accounts
            }

        req_account_id = str(body.get("account_id") or "").strip().lower()
        selected_account: dict[str, Any] | None = None
        if req_account_id:
            selected_account = next(
                (a for a in plat_accounts if a["account_id"] == req_account_id),
                None,
            )
            if selected_account is None:
                self._send_json(
                    {"error": f"账号不存在: {plat_key}/{req_account_id}"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
        else:
            enabled_accts = [a for a in plat_accounts if a.get("enabled", True)]
            # Prefer first enabled account with remaining daily quota; fallback to default
            selected_account = next(
                (
                    a
                    for a in enabled_accts
                    if acct_pushed.get(a["account_id"], 0) < int(a.get("daily_limit", 1))
                ),
                None,
            ) or next((a for a in plat_accounts if a["account_id"] == "default"), plat_accounts[0])

        selected_account_id = str(selected_account["account_id"])
        acct_today_cnt = int(acct_pushed.get(selected_account_id, 0))
        acct_daily_lim = int(
            selected_account.get("daily_limit", daily_limits.get(plat_key, 99))
        )
        acct_cdp_url = resolve_account_cdp_url(draft["project_id"], plat_key, selected_account_id)

        dry_run = bool(body.get("dry_run", False))
        if not dry_run and not force:
            if acct_today_cnt >= acct_daily_lim:
                self._send_json(
                    {
                        "error": f"账号「{selected_account.get('display_name') or selected_account_id}」已达今日发布上限（{acct_today_cnt}/{acct_daily_lim}），请切换其他矩阵账号或在「⚙️ 平台管理」调高上限",
                        "code": "daily_limit_reached",
                        "account_id": selected_account_id,
                        "today_count": acct_today_cnt,
                        "daily_limit": acct_daily_lim,
                    },
                    HTTPStatus.CONFLICT,
                )
                return
        raw_video_mode = str(body.get("video_mode") or "story_broll").strip() or "story_broll"
        auto_materialized = False
        if not draft["draft_dir"] or not Path(draft["draft_dir"]).is_dir():
            draft = self._materialize_draft_bundle(project, draft, dry_run=dry_run)
            auto_materialized = True

        auto_video_generated = False
        if not dry_run and draft["platform"] in ("douyin", "channels", "bilibili", "tiktok"):
            short_mp4 = Path(draft["draft_dir"]) / "video" / "short_video.mp4"
            if not short_mp4.is_file() or short_mp4.stat().st_size <= 0:
                import video_maker  # noqa: E402

                try:
                    resolved_video_mode = video_maker.normalize_video_mode(raw_video_mode)
                except ValueError:
                    resolved_video_mode = "story_broll"
                video_maker.generate_short_video_for_bundle(
                    Path(draft["draft_dir"]),
                    video_mode=resolved_video_mode,
                    dialogue=False,
                    dry_run=False,
                )
                auto_video_generated = True

        saved_trend_titles = [
            str(t.get("title") or "").strip()
            for t in saved_trends
            if str(t.get("title") or "").strip()
        ]
        matched_tags = match_trending_hashtags(
            str(draft.get("title") or ""),
            "",
            hot_trends=saved_trend_titles,
            limit=3,
        )
        copied_hashtags = " ".join(matched_tags)

        proj_profile_root = self.cfg.profile_root / draft["project_id"]
        if dry_run:
            with ProjectStore(self.cfg.db_path) as store:
                updated = store.update_draft_status(
                    draft_id,
                    "in_draft_box",
                    published_account_id=selected_account_id,
                )
            msg = (
                "已自动生成本地草稿与封面并打开草稿箱常驻窗口（仅存草稿·请人工确认发布）"
                if auto_materialized
                else "已打开对应平台草稿箱常驻窗口（仅存草稿·请人工确认发布）"
            )
            self._send_json(
                {
                    "ok": True,
                    "draft_only": DRAFT_ONLY,
                    "dry_run": True,
                    "push_status": "dry_run_ok",
                    "account_id": selected_account_id,
                    "cdp_url": acct_cdp_url,
                    "auto_materialized": auto_materialized,
                    "auto_video_generated": auto_video_generated,
                    "copied_hashtags": copied_hashtags,
                    "pid": None,
                    "draft": updated,
                    "message": msg,
                },
                HTTPStatus.OK,
            )
            return

        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "push_to_draft_box.py"),
            "--draft-dir",
            draft["draft_dir"],
            "--platforms",
            draft["platform"],
            "--profile-root",
            str(proj_profile_root),
            "--unified-browser",
            "--non-interactive",
            "--project",
            draft["project_id"],
            "--cdp-url",
            acct_cdp_url,
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.cfg.repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self._send_json(
                {
                    "ok": False,
                    "draft_only": DRAFT_ONLY,
                    "dry_run": False,
                    "push_status": "timeout",
                    "auto_materialized": auto_materialized,
                    "auto_video_generated": auto_video_generated,
                    "copied_hashtags": copied_hashtags,
                    "draft": draft,
                    "message": "自动填写超时（180秒），草稿已保留在待推送列表，请检查浏览器状态后重试",
                },
                HTTPStatus.OK,
            )
            return

        from run_daily_rewrite_and_draft import parse_push_results_from_stdout  # noqa: E402

        parsed_results = parse_push_results_from_stdout(proc.stdout or "")
        plat_key = str(draft["platform"]).strip().lower()
        push_result = next(
            (r for r in parsed_results if str(r.get("platform") or "").strip().lower() == plat_key),
            parsed_results[0] if parsed_results else {},
        )
        actual_status = str(
            push_result.get("status") or ("failed" if proc.returncode != 0 else "unknown")
        ).strip().lower()
        detail = str(push_result.get("detail") or "").strip()
        if not detail and proc.stderr:
            detail = proc.stderr.strip().splitlines()[-1][:200]
        if str(push_result.get("copied_hashtags") or "").strip():
            copied_hashtags = str(push_result["copied_hashtags"]).strip()

        if actual_status == "draft_saved":
            with ProjectStore(self.cfg.db_path) as store:
                updated = store.update_draft_status(
                    draft_id,
                    "in_draft_box",
                    published_account_id=selected_account_id,
                )
            if auto_video_generated:
                msg = "已自动合成短视频并填完存入草稿箱（已置顶窗口·请人工确认发布）"
            elif auto_materialized:
                msg = "已自动生成素材并填完存入草稿箱（已置顶窗口·请人工确认发布）"
            else:
                msg = "已自动填完并确认存入草稿箱（已置顶窗口·请人工确认发布）"
            self._send_json(
                {
                    "ok": True,
                    "draft_only": DRAFT_ONLY,
                    "dry_run": False,
                    "push_status": "draft_saved",
                    "account_id": selected_account_id,
                    "cdp_url": acct_cdp_url,
                    "auto_materialized": auto_materialized,
                    "auto_video_generated": auto_video_generated,
                    "copied_hashtags": copied_hashtags,
                    "draft": updated,
                    "message": msg,
                },
                HTTPStatus.OK,
            )
            return

        fail_msg = f"未能确认存入草稿箱（{actual_status}）：{detail or '请检查浏览器登录态或页面提示后重试'}（草稿已保留在列表中）"
        self._send_json(
            {
                "ok": False,
                "draft_only": DRAFT_ONLY,
                "dry_run": False,
                "push_status": actual_status,
                "auto_materialized": auto_materialized,
                "auto_video_generated": auto_video_generated,
                "copied_hashtags": copied_hashtags,
                "draft": draft,
                "message": fail_msg,
            },
            HTTPStatus.OK,
        )

    def _handle_draft_generate_media(
        self,
        project_id: str,
        draft_id: int,
        body: dict[str, Any],
    ) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            draft = store.get_draft(draft_id)
            if not draft or str(draft.get("project_id") or "") != project_id:
                self._send_json({"error": f"Draft not found: {draft_id}"}, HTTPStatus.NOT_FOUND)
                return

        dry_run = bool(body.get("dry_run", False))
        raw_video_mode = str(body.get("video_mode") or "story_broll").strip() or "story_broll"
        raw_title_style = str(body.get("title_style") or "auto").strip() or "auto"

        import video_maker  # noqa: E402

        try:
            resolved_video_mode = video_maker.normalize_video_mode(raw_video_mode)
        except ValueError:
            resolved_video_mode = "story_broll"
        resolved_title_style = video_maker.normalize_title_card_style(raw_title_style)

        if dry_run:
            with self.server.generating_lock:
                self.server.generating_draft_ids.add(int(draft_id))
                self.server.generating_errors.pop(int(draft_id), None)
            en_video_res: dict[str, Any] | None = None
            try:
                plat_key = str(draft.get("platform") or "").strip().lower()
                dir_missing = not draft.get("draft_dir") or not Path(str(draft["draft_dir"])).is_dir()
                text_media_missing = (
                    plat_key in ("wechat", "xiaohongshu")
                    and not self._is_draft_media_ready(plat_key, str(draft.get("draft_dir") or ""))
                )
                if dir_missing or text_media_missing:
                    try:
                        draft = self._materialize_draft_bundle(project, draft, dry_run=True)
                    except Exception as exc:
                        self._send_json({"error": f"生成图文素材失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                        return

                ddir_path = Path(str(draft["draft_dir"]))
                if plat_key in ("douyin", "channels", "bilibili"):
                    short_mp4 = ddir_path / "video" / "short_video.mp4"
                    if True or not short_mp4.is_file() or short_mp4.stat().st_size <= 0:
                        try:
                            video_maker.generate_short_video_for_bundle(
                                ddir_path,
                                video_mode=resolved_video_mode,
                                title_style=resolved_title_style,
                                target_platform=plat_key,
                                dialogue=False,
                                dry_run=True,
                            )
                        except Exception as exc:
                            self._send_json({"error": f"生成素材失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                            return
                elif plat_key in GLOBAL_PLATFORMS:
                    src_mp4 = ddir_path / "video" / "short_video.mp4"
                    en_mp4 = ddir_path / "video" / "short_video_en.mp4"
                    need_en_video = (
                        plat_key == "tiktok"
                        or (src_mp4.is_file() and src_mp4.stat().st_size > 0)
                        or bool(body.get("generate_video", False))
                    )
                    if need_en_video:
                        try:
                            if str(draft.get("source_type") or "") == "user_upload" and src_mp4.is_file():
                                en_mode = str(body.get("video_en_mode") or "dub_and_sub").strip().lower()
                                meta_file = ddir_path / "meta.json"
                                if not body.get("video_en_mode") and meta_file.is_file():
                                    try:
                                        m_obj = json.loads(meta_file.read_text(encoding="utf-8"))
                                        if m_obj.get("video_en_mode"):
                                            en_mode = str(m_obj["video_en_mode"]).strip().lower()
                                    except (OSError, ValueError):
                                        pass
                                en_video_res = video_maker.translate_user_video_to_english(
                                    src_mp4,
                                    en_mp4,
                                    mode=en_mode,
                                    title_hint=str(draft.get("title") or ""),
                                    dry_run=True,
                                )
                            else:
                                en_video_res = video_maker.generate_short_video_for_bundle(
                                    ddir_path,
                                    video_mode=resolved_video_mode,
                                    title_style=resolved_title_style,
                                    target_platform=plat_key,
                                    dialogue=False,
                                    lang="en",
                                    dry_run=True,
                                )
                        except Exception as exc:
                            self._send_json({"error": f"生成英文视频素材失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                            return
                media_ready = True
            finally:
                with self.server.generating_lock:
                    self.server.generating_draft_ids.discard(int(draft_id))

            en_mp4_after = Path(str(draft.get("draft_dir") or "")) / "video" / "short_video_en.mp4"
            self._send_json(
                {
                    "ok": bool(media_ready),
                    "draft_only": DRAFT_ONLY,
                    "dry_run": True,
                    "draft_id": draft_id,
                    "platform": draft["platform"],
                    "media_ready": bool(media_ready),
                    "video_mode": resolved_video_mode,
                    "video_lang": "en" if str(draft.get("platform") or "").strip().lower() in GLOBAL_PLATFORMS else "zh",
                    "has_english_video": en_mp4_after.is_file() and en_mp4_after.stat().st_size > 0,
                    **({"video_result": en_video_res} if en_video_res is not None else {}),
                    "draft": draft,
                    "message": "素材生成成功，现在可以点击发布！",
                },
                HTTPStatus.OK,
            )
            return

        # Async bounded-queue execution for real generation (dry_run=False) -> immediate 202 Accepted
        with self.server.generating_lock:
            if int(draft_id) in self.server.generating_draft_ids:
                q_pos = (
                    self.server.queued_draft_ids.index(int(draft_id)) + 1
                    if int(draft_id) in self.server.queued_draft_ids
                    else 0
                )
                self._send_json(
                    {
                        "ok": True,
                        "draft_only": DRAFT_ONLY,
                        "dry_run": False,
                        "started": False,
                        "already_running": True,
                        "media_generating": True,
                        "media_queued": q_pos > 0,
                        "queue_position": q_pos,
                        "draft_id": draft_id,
                        "platform": draft["platform"],
                        "video_mode": resolved_video_mode,
                        "message": (
                            f"已在队列中（当前排第 {q_pos} 位），后台自动依次生成"
                            if q_pos > 0
                            else "素材正在后台生成中，完成后页面将自动刷新"
                        ),
                    },
                    HTTPStatus.ACCEPTED,
                )
                return

        server_ref = self.server
        plat_init = str(draft.get("platform") or "").strip().lower()
        ddir_init = Path(str(draft.get("draft_dir") or "")) if draft.get("draft_dir") else None
        src_mp4_init = (ddir_init / "video" / "short_video.mp4") if (ddir_init and ddir_init.is_dir()) else None
        is_video_job = (
            plat_init in ("douyin", "channels", "bilibili", "tiktok")
            or (
                plat_init in GLOBAL_PLATFORMS
                and (
                    (src_mp4_init is not None and src_mp4_init.is_file() and src_mp4_init.stat().st_size > 0)
                    or bool(body.get("generate_video", False))
                )
            )
        )

        def _bg_generate_media() -> None:
            cur_draft = dict(draft)
            plat_key = str(cur_draft.get("platform") or "").strip().lower()
            dir_missing = not cur_draft.get("draft_dir") or not Path(str(cur_draft["draft_dir"])).is_dir()
            text_media_missing = (
                plat_key in ("wechat", "xiaohongshu")
                and not self._is_draft_media_ready(plat_key, str(cur_draft.get("draft_dir") or ""))
            )
            if dir_missing or text_media_missing:
                lock_seed = str(Path(str(cur_draft.get("draft_dir") or f"draft-{draft_id}")).resolve()) if cur_draft.get("draft_dir") else f"draft-{draft_id}"
                with server_ref.get_bundle_lock(f"{lock_seed}::text_media"):
                    still_dir_missing = not cur_draft.get("draft_dir") or not Path(str(cur_draft["draft_dir"])).is_dir()
                    still_text_missing = (
                        plat_key in ("wechat", "xiaohongshu")
                        and not self._is_draft_media_ready(plat_key, str(cur_draft.get("draft_dir") or ""))
                    )
                    if still_dir_missing or still_text_missing:
                        cur_draft = self._materialize_draft_bundle(project, cur_draft, dry_run=False)

            ddir_path = Path(str(cur_draft["draft_dir"]))
            if plat_key in ("douyin", "channels", "bilibili"):
                with server_ref.get_bundle_lock(f"{ddir_path.resolve()}::video_zh"):
                    short_mp4 = ddir_path / "video" / "short_video.mp4"
                    if not short_mp4.is_file() or short_mp4.stat().st_size <= 0:
                        video_maker.generate_short_video_for_bundle(
                            ddir_path,
                            video_mode=resolved_video_mode,
                            title_style=resolved_title_style,
                            target_platform=plat_key,
                            dialogue=False,
                            dry_run=False,
                        )
            elif plat_key in GLOBAL_PLATFORMS:
                with server_ref.get_bundle_lock(f"{ddir_path.resolve()}::video_en"):
                    ov_cov_ready = self._ensure_overseas_english_cover(
                        ddir_path,
                        plat_key,
                        brand_name=str(project.get("name") or ""),
                        dry_run=False,
                    )
                    if ov_cov_ready is not None:
                        with ProjectStore(self.cfg.db_path) as store:
                            store.update_draft_bundle(
                                int(draft_id),
                                draft_dir=str(ddir_path),
                                cover_path=str(ov_cov_ready),
                            )
                    src_mp4 = ddir_path / "video" / "short_video.mp4"
                    en_mp4 = ddir_path / "video" / "short_video_en.mp4"
                    if not en_mp4.is_file() or en_mp4.stat().st_size <= 0:
                        need_en_video = (
                            plat_key == "tiktok"
                            or (src_mp4.is_file() and src_mp4.stat().st_size > 0)
                            or bool(body.get("generate_video", False))
                        )
                        if need_en_video:
                            if str(cur_draft.get("source_type") or "") == "user_upload" and src_mp4.is_file():
                                en_mode = str(body.get("video_en_mode") or "dub_and_sub").strip().lower()
                                meta_file = ddir_path / "meta.json"
                                if not body.get("video_en_mode") and meta_file.is_file():
                                    try:
                                        m_obj = json.loads(meta_file.read_text(encoding="utf-8"))
                                        if m_obj.get("video_en_mode"):
                                            en_mode = str(m_obj["video_en_mode"]).strip().lower()
                                    except (OSError, ValueError):
                                        pass
                                video_maker.translate_user_video_to_english(
                                    src_mp4,
                                    en_mp4,
                                    mode=en_mode,
                                    title_hint=str(cur_draft.get("title") or ""),
                                    dry_run=False,
                                )
                            else:
                                video_maker.generate_short_video_for_bundle(
                                    ddir_path,
                                    video_mode=resolved_video_mode,
                                    title_style=resolved_title_style,
                                    target_platform=plat_key,
                                    dialogue=False,
                                    lang="en",
                                    dry_run=False,
                                )

        queue_pos = server_ref.submit_media_job([int(draft_id)], _bg_generate_media, is_video=is_video_job)

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "dry_run": False,
                "started": True,
                "media_generating": True,
                "media_queued": queue_pos > 0,
                "queue_position": queue_pos,
                "draft_id": draft_id,
                "platform": draft["platform"],
                "video_mode": resolved_video_mode,
                "message": (
                    f"已加入素材生成队列（当前排第 {queue_pos} 位），后台将依次生成，不会卡顿"
                    if queue_pos > 0
                    else "已转入后台生成素材，完成后页面将自动刷新"
                ),
            },
            HTTPStatus.ACCEPTED,
        )

    def _handle_draft_render_video(
        self,
        project_id: str,
        draft_id: int,
        body: dict[str, Any],
    ) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        with ProjectStore(self.cfg.db_path) as store:
            draft = store.get_draft(draft_id)
            if not draft:
                self._send_json({"error": f"Draft not found: {draft_id}"}, HTTPStatus.NOT_FOUND)
                return
            project = store.get_project(project_id) or store.get_project(draft["project_id"])
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return

        dry_run = bool(body.get("dry_run", False))
        dialogue = bool(body.get("dialogue", False))
        no_bgm = bool(body.get("no_bgm", False))
        enable_i2v = bool(body.get("enable_i2v", True))
        raw_video_mode = body.get("video_mode")
        raw_title_style = str(body.get("title_style") or "auto").strip() or "auto"
        scenes = int(body.get("scenes", 12))

        import video_maker  # noqa: E402

        resolved_title_style = video_maker.normalize_title_card_style(raw_title_style)
        try:
            resolved_mode = video_maker.normalize_video_mode(
                str(raw_video_mode) if raw_video_mode is not None else None,
                enable_i2v=enable_i2v,
            )
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if not draft["draft_dir"] or not Path(draft["draft_dir"]).is_dir():
            draft = self._materialize_draft_bundle(project, draft, dry_run=dry_run)

        try:
            res = video_maker.generate_short_video_for_bundle(
                Path(draft["draft_dir"]),
                scene_count=scenes,
                dialogue=dialogue,
                no_bgm=no_bgm,
                enable_i2v=enable_i2v,
                video_mode=resolved_mode,
                title_style=resolved_title_style,
                target_platform=str(draft.get("platform") or "").strip().lower() or None,
                dry_run=dry_run,
            )
        except Exception as exc:
            self._send_json({"error": f"合成短视频失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if not res.get("ok"):
            self._send_json(
                {"error": str(res.get("error") or "合成短视频失败"), "status": res.get("status")},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "video_mode": res.get("video_mode", resolved_mode),
                "estimated_cost_cny": res.get("estimated_cost_cny"),
                "full_happywan_applied": bool(res.get("full_happywan_applied", False)),
                "short_headline": res.get("short_headline"),
                "public_video_count": int(res.get("public_video_count") or 0),
                "tweet_card_count": int(res.get("tweet_card_count") or 0),
                "dialogue_mode": bool(res.get("dialogue_mode", dialogue)),
                "i2v_applied": bool(res.get("i2v_applied", False)),
                "video_mp4": res.get("video_mp4"),
                "scene_count": res.get("scene_count"),
                "status": res.get("status"),
            },
            HTTPStatus.OK,
        )

    def _handle_benchmarks_fetch(self, project_id: str, body: dict[str, Any]) -> None:
        dry_run = bool(body.get("dry_run", True))
        fetch_mode = str(body.get("fetch_mode") or "").strip().lower()
        target_account_id = str(body.get("account_id") or "").strip() or None
        today_str = dt.date.today().isoformat()
        needs_login = False
        rate_limited = False
        warning_msg = ""

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return

            all_accounts = project.get("benchmark_accounts") or []
            if target_account_id:
                target_accounts = [
                    a
                    for a in all_accounts
                    if str(a.get("id") or a.get("name") or "") == target_account_id
                ]
            else:
                target_accounts = list(all_accounts)

            # Batch-fetch name-based WeChat MP accounts only when not using public_search mode
            wechat_articles_by_name: dict[str, list[dict[str, Any]]] = {}
            if not dry_run and fetch_mode != "public_search":
                mp_names = [
                    str(a.get("name") or "").strip()
                    for a in target_accounts
                    if is_wechat_mp_name_account(a) and str(a.get("name") or "").strip()
                ]
                if mp_names:
                    wechat_profile = get_project_profile_dir(
                        project_id, "wechat", root=self.cfg.profile_root
                    )
                    mp_res = fetch_wechat_mp_articles_via_profile(
                        mp_names,
                        wechat_profile,
                    )
                    wechat_articles_by_name = mp_res.get("accounts") or {}
                    needs_login = bool(mp_res.get("needs_login"))
                    rate_limited = bool(mp_res.get("rate_limited"))
                    if mp_res.get("error"):
                        warning_msg = str(mp_res["error"])

            results: list[dict[str, Any]] = []
            for acc in target_accounts:
                acc_id = str(acc.get("id") or acc.get("name") or "bench")
                acc_name = str(acc.get("name") or "").strip()
                raw_feed_url = str(acc.get("feed_url") or acc.get("url") or "").strip()
                has_http_feed = raw_feed_url.lower().startswith(("http://", "https://"))
                limit = int(acc.get("daily_history_limit", 10))
                if dry_run:
                    raw_items = _build_dry_run_items(acc_id, today_str)
                elif has_http_feed:
                    raw_items = fetch_account_feed(raw_feed_url)
                elif fetch_mode == "public_search":
                    search_url = build_public_search_rss_url(acc_name)
                    raw_items = fetch_account_feed(search_url) if search_url else []
                elif is_wechat_mp_name_account(acc):
                    raw_items = wechat_articles_by_name.get(acc_name, [])
                    if not raw_items and not needs_login:
                        search_url = build_public_search_rss_url(acc_name)
                        if search_url:
                            raw_items = fetch_account_feed(search_url)
                else:
                    search_url = build_public_search_rss_url(acc_name)
                    raw_items = fetch_account_feed(search_url) if search_url else []
                res = ingest_benchmark_items(
                    store,
                    project_id,
                    acc,
                    raw_items,
                    today_str=today_str,
                    daily_history_limit=limit,
                )
                results.append(res)

        self._send_json(
            {
                "project_id": project_id,
                "dry_run": dry_run,
                "fetch_mode": fetch_mode or "auto",
                "accounts": results,
                "total_ingested": sum(r["total_ingested"] for r in results),
                "total_skipped_duplicate": sum(r["skipped_duplicate"] for r in results),
                "total_deferred_by_quota": sum(r["deferred_by_quota"] for r in results),
                "needs_login": needs_login,
                "rate_limited": rate_limited,
                "warning": warning_msg,
            }
        )

    def _parse_requested_platforms(
        self,
        body: dict[str, Any],
    ) -> tuple[list[str] | None, list[str], list[str]]:
        """Resolve optional explicit `platforms` filter alongside extra domestic & global lists."""
        locked_global = self._is_global_platform_locked("x")
        raw_explicit = body.get("platforms")
        allowed_platforms: list[str] | None = None
        if isinstance(raw_explicit, list) and len(raw_explicit) > 0:
            cleaned = list(
                dict.fromkeys(
                    str(p).strip().lower()
                    for p in raw_explicit
                    if str(p).strip().lower() in SUPPORTED_PLATFORMS
                )
            )
            if locked_global:
                cleaned = [p for p in cleaned if p not in GLOBAL_PLATFORMS]
            allowed_platforms = cleaned
            requested_extra_domestic = [p for p in cleaned if p in EXTRA_DOMESTIC_PLATFORMS]
            requested_globals = [p for p in cleaned if p in GLOBAL_PLATFORMS]
            return allowed_platforms, requested_extra_domestic, requested_globals

        extra_domestic_flag = bool(body.get("extra_domestic", False))
        raw_extra_dom = body.get("extra_domestic_platforms")
        requested_extra_domestic = []
        if isinstance(raw_extra_dom, list) and raw_extra_dom:
            requested_extra_domestic = list(
                dict.fromkeys(
                    str(p).strip().lower()
                    for p in raw_extra_dom
                    if str(p).strip().lower() in EXTRA_DOMESTIC_PLATFORMS
                )
            )
        elif extra_domestic_flag:
            requested_extra_domestic = list(EXTRA_DOMESTIC_PLATFORMS)

        include_global = bool(body.get("include_global", False))
        raw_global_plats = body.get("global_platforms")
        requested_globals = []
        if isinstance(raw_global_plats, list) and raw_global_plats:
            requested_globals = list(
                dict.fromkeys(
                    str(p).strip().lower()
                    for p in raw_global_plats
                    if str(p).strip().lower() in GLOBAL_PLATFORMS
                )
            )
        elif include_global:
            requested_globals = ["x", "facebook"]
        if requested_globals and locked_global:
            requested_globals = []

        return None, requested_extra_domestic, requested_globals

    def _register_bundle_drafts(
        self,
        project_id: str,
        bundle_dir: Path,
        *,
        source_type: str,
        source_ref: str,
        allowed_platforms: list[str] | set[str] | None = None,
    ) -> list[dict[str, Any]]:
        allowed_set = (
            {str(p).strip().lower() for p in allowed_platforms if str(p).strip()}
            if allowed_platforms is not None
            else None
        )
        created_records: list[dict[str, Any]] = []
        with ProjectStore(self.cfg.db_path) as store:
            for plat, meta_rel, cover_candidates in (
                (
                    "xiaohongshu",
                    "xiaohongshu/post.json",
                    ("xiaohongshu/cards/card_01.png", "xiaohongshu/cards/card_01.html"),
                ),
                (
                    "douyin",
                    "douyin/post.json",
                    ("douyin/cards/card_01.png", "douyin/cards/card_01.html"),
                ),
                (
                    "wechat",
                    "wechat/meta.json",
                    ("wechat/cover.png", "wechat/cover.html"),
                ),
                (
                    "channels",
                    "channels/post.json",
                    ("channels/cards/card_01.png", "channels/cards/card_01.html"),
                ),
            ):
                if allowed_set is not None and plat not in allowed_set:
                    continue
                meta_path = bundle_dir / meta_rel
                meta_obj = (
                    json.loads(meta_path.read_text(encoding="utf-8"))
                    if meta_path.is_file()
                    else {}
                )
                title = str(meta_obj.get("title") or source_ref)
                plat_warnings = len(meta_obj.get("compliance_warnings") or [])
                cover_path = ""
                for cand in cover_candidates:
                    cpath = bundle_dir / cand
                    if cpath.is_file():
                        cover_path = str(cpath)
                        break
                rec = store.create_draft_record(
                    project_id,
                    source_type=source_type,
                    source_ref=source_ref,
                    platform=plat,
                    title=title,
                    status="needs_review" if plat_warnings > 0 else "draft_generated",
                    draft_dir=str(bundle_dir),
                    cover_path=cover_path,
                    warnings_count=plat_warnings,
                )
                rec["media_ready"] = self._is_draft_media_ready(plat, str(bundle_dir))
                created_records.append(rec)

            for gplat, gmeta_rel, gcover_candidates in (
                (
                    "zhihu",
                    "zhihu/post.json",
                    ("zhihu/cover.png", "wechat/cover.png", "xiaohongshu/cards/card_01.png"),
                ),
                (
                    "bilibili",
                    "bilibili/post.json",
                    ("bilibili/cover.png", "wechat/cover.png", "xiaohongshu/cards/card_01.png"),
                ),
                (
                    "toutiao",
                    "toutiao/post.json",
                    ("toutiao/cover.png", "wechat/cover.png", "xiaohongshu/cards/card_01.png"),
                ),
                (
                    "x",
                    "x/post.json",
                    ("x/cover_en.png", "x/cover.png", "wechat/cover_raw.png", "visuals/hero_landscape.png", "visuals/hero_portrait.png", "x/cover.html"),
                ),
                (
                    "facebook",
                    "facebook/post.json",
                    ("facebook/cover_en.png", "facebook/cover.png", "wechat/cover_raw.png", "visuals/hero_landscape.png", "visuals/hero_portrait.png", "facebook/cover.html"),
                ),
                (
                    "linkedin",
                    "linkedin/post.json",
                    ("linkedin/cover_en.png", "linkedin/cover.png", "wechat/cover_raw.png", "visuals/hero_landscape.png", "visuals/hero_portrait.png", "linkedin/cover.html"),
                ),
                (
                    "threads",
                    "threads/post.json",
                    ("threads/cover_en.png", "threads/cover.png", "wechat/cover_raw.png", "visuals/hero_landscape.png", "visuals/hero_portrait.png", "threads/cover.html"),
                ),
                (
                    "instagram",
                    "instagram/post.json",
                    ("instagram/cover_en.png", "instagram/cover.png", "wechat/cover_raw.png", "visuals/hero_portrait.png", "visuals/hero_landscape.png", "instagram/cover.html"),
                ),
                (
                    "tiktok",
                    "tiktok/post.json",
                    ("tiktok/cover_en.png", "tiktok/cover.png", "wechat/cover_raw.png", "visuals/hero_portrait.png", "visuals/hero_landscape.png", "tiktok/cover.html"),
                ),
            ):
                if allowed_set is not None and gplat not in allowed_set:
                    continue
                gmeta_path = bundle_dir / gmeta_rel
                if not gmeta_path.is_file() or gmeta_path.stat().st_size <= 0:
                    continue
                try:
                    gmeta_obj = json.loads(gmeta_path.read_text(encoding="utf-8"))
                except ValueError:
                    gmeta_obj = {}
                gtitle = str(gmeta_obj.get("title") or source_ref)
                gwarnings = len(gmeta_obj.get("compliance_warnings") or [])
                gcover = ""
                for cand in gcover_candidates:
                    cpath = bundle_dir / cand
                    if cpath.is_file():
                        gcover = str(cpath)
                        break
                grec = store.create_draft_record(
                    project_id,
                    source_type=source_type,
                    source_ref=source_ref,
                    platform=gplat,
                    title=gtitle,
                    status="needs_review" if gwarnings > 0 else "draft_generated",
                    draft_dir=str(bundle_dir),
                    cover_path=gcover,
                    warnings_count=gwarnings,
                )
                grec["media_ready"] = self._is_draft_media_ready(gplat, str(bundle_dir))
                created_records.append(grec)
        return created_records

    def _handle_benchmarks_import_url(self, project_id: str, body: dict[str, Any]) -> None:
        url = str(body.get("url") or "").strip()
        if not is_safe_public_http_url(url):
            self._send_json(
                {"error": "仅允许公开的 http:// 或 https:// 文章链接，已拦截本机/内网或非法地址"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        account_id = str(body.get("account_id") or "").strip()
        generate_drafts = bool(body.get("generate_drafts", False))
        dry_run = bool(body.get("dry_run", False))
        today_str = dt.date.today().isoformat()

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return

        if dry_run:
            title = str(body.get("title") or "").strip() or f"导入文章：{url}"
            excerpt = str(body.get("excerpt") or "").strip() or f"来源于 {url} 的公开文章摘要。"
            article = {"url": url, "title": title, "excerpt": excerpt}
        else:
            try:
                article = fetch_public_article_preview(url)
            except Exception as exc:
                self._send_json(
                    {"error": f"抓取公开文章失败，请确认链接可公开访问: {exc}"},
                    HTTPStatus.BAD_GATEWAY,
                )
                return

        matched_account = None
        for acc in project.get("benchmark_accounts") or []:
            if account_id and str(acc.get("id") or acc.get("name") or "") == account_id:
                matched_account = acc
                break
        target_account = matched_account or {
            "id": account_id or "manual-url",
            "name": account_id or "手动导入链接",
            "platform": "wechat",
            "daily_history_limit": 10,
        }

        with ProjectStore(self.cfg.db_path) as store:
            ingest_res = ingest_benchmark_items(
                store,
                project_id,
                target_account,
                [
                    {
                        "title": article["title"],
                        "url": article["url"],
                        "published_date": today_str,
                    }
                ],
                today_str=today_str,
                daily_history_limit=int(target_account.get("daily_history_limit", 10)),
            )

        created_drafts: list[dict[str, Any]] = []
        if generate_drafts:
            force_import = bool(body.get("force", False))
            if not force_import:
                with ProjectStore(self.cfg.db_path) as store:
                    gen_bm_urls, gen_bm_titles = self._collect_generated_benchmark_keys(store, project_id)
                norm_imp_url = self._norm_hot_key(article["url"])
                norm_imp_title = self._norm_hot_key(article["title"])
                if (norm_imp_url and norm_imp_url in gen_bm_urls) or (
                    norm_imp_title and norm_imp_title in gen_bm_titles
                ):
                    self._send_json(
                        {
                            "error": f"该对标文章已生成过草稿（《{article['title']}》），请直接前往「草稿发布」查看，勿重复生成",
                            "code": "duplicate_benchmark",
                            "matched_title": article["title"],
                        },
                        HTTPStatus.CONFLICT,
                    )
                    return
            example_topics = self.cfg.repo_root / "content" / "topics.example.json"
            base_brand: dict[str, Any] = {}
            if example_topics.is_file():
                try:
                    base_brand = json.loads(example_topics.read_text(encoding="utf-8")).get("brand") or {}
                except ValueError:
                    base_brand = {}
            merged_brand = {
                **base_brand,
                **(project.get("product_brief") or {}),
                "name": project["name"],
            }
            topic_id = f"import-{dt.datetime.now().strftime('%Y%m%d%H%M%S')}"
            excerpt_snippet = article["excerpt"][:260] or article["title"]
            runtime_payload = {
                "brand": merged_brand,
                "topics": [
                    {
                        "id": topic_id,
                        "title": article["title"],
                        "angle": f"基于公开对标文章《{article['title']}》的观点拆解与场景化改写：{excerpt_snippet}",
                        "cta_hint": f"结合「{project['name']}」的真实日常场景，欢迎在评论区分享你的体验或想法",
                    }
                ],
            }
            proj_out_dir = self.cfg.drafts_root / project_id
            proj_out_dir.mkdir(parents=True, exist_ok=True)
            allowed_platforms, req_extra_dom, req_globals = self._parse_requested_platforms(body)
            x_lang = "zh" if str(body.get("x_lang") or "en").strip().lower() == "zh" else "en"
            if req_extra_dom or req_globals:
                res = rewrite_article_to_four_platforms(
                    source_title=article["title"],
                    source_url=article["url"],
                    source_account="",
                    out_dir=proj_out_dir,
                    project_name=project["name"],
                    product_brief=project.get("product_brief") or {},
                    source_body=excerpt_snippet,
                    dry_run=dry_run or (not _has_effective_llm_key()),
                    no_png=dry_run,
                    extra_domestic_platforms=req_extra_dom or None,
                    global_platforms=req_globals or None,
                    x_lang=x_lang,
                )
                created_drafts = self._register_bundle_drafts(
                    project_id,
                    Path(res["bundle_dir"]),
                    source_type="benchmark_today",
                    source_ref=article["url"] or topic_id,
                    allowed_platforms=allowed_platforms,
                )
            else:
                runtime_topics_path = proj_out_dir / "_import_topic_runtime.json"
                runtime_topics_path.write_text(
                    json.dumps(runtime_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                res = run_daily_pipeline(
                    topics_path=runtime_topics_path,
                    topic_id=topic_id,
                    out_dir=proj_out_dir,
                    dry_run=dry_run,
                    no_png=dry_run,
                    notify_wecom=False,
                )
                created_drafts = self._register_bundle_drafts(
                    project_id,
                    Path(res["bundle_dir"]),
                    source_type="benchmark_today",
                    source_ref=article["url"] or str(res["topic_id"]),
                    allowed_platforms=allowed_platforms,
                )

        self._send_json(
            {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "article": article,
                "ingest": ingest_res,
                "created_drafts": created_drafts,
            },
            HTTPStatus.CREATED if created_drafts else HTTPStatus.OK,
        )

    def _handle_benchmarks_rewrite(self, project_id: str, body: dict[str, Any]) -> None:
        title = str(body.get("title") or "").strip()
        url = str(body.get("url") or "").strip()
        account_id = str(body.get("account_id") or "").strip()
        if not title and not url:
            self._send_json({"error": "请提供对标文章标题或公开链接"}, HTTPStatus.BAD_REQUEST)
            return
        if url and not is_safe_public_http_url(url):
            self._send_json(
                {"error": "仅允许公开的 http:// 或 https:// 文章链接，已拦截本机/内网或非法地址"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            own_project_name = str(project.get("name") or "").strip()
            benchmark_redact_names = self._collect_project_benchmark_redact_names(
                store, project_id, own_project_name, project=project
            )
            resolved_source_account = account_id
            if account_id:
                for acc in project.get("benchmark_accounts") or []:
                    if not isinstance(acc, dict):
                        continue
                    aid = str(acc.get("id") or acc.get("account_id") or "").strip()
                    if aid == account_id:
                        resolved_source_account = (
                            str(acc.get("name") or acc.get("account_name") or "").strip() or account_id
                        )
                        break
            if own_project_name and resolved_source_account == own_project_name:
                resolved_source_account = ""
            force = bool(body.get("force", False))
            if not force:
                gen_bm_urls, gen_bm_titles = self._collect_generated_benchmark_keys(store, project_id)
                norm_bm_url = self._norm_hot_key(url)
                norm_bm_title = self._norm_hot_key(title)
                if (norm_bm_url and norm_bm_url in gen_bm_urls) or (
                    norm_bm_title and norm_bm_title in gen_bm_titles
                ):
                    self._send_json(
                        {
                            "error": f"该对标文章已洗过稿并生成草稿（《{title or url}》），请直接前往「草稿发布」查看，勿重复洗稿",
                            "code": "duplicate_benchmark",
                            "matched_title": title or url,
                        },
                        HTTPStatus.CONFLICT,
                    )
                    return
            if not force and title:
                existing_drafts = store.list_drafts(project_id, limit=500)
                existing_titles = [
                    str(d.get("title") or "").strip()
                    for d in existing_drafts
                    if (
                        str(d.get("draft_dir") or "").strip()
                        or d.get("status") in ("in_draft_box", "published")
                    )
                    and str(d.get("title") or "").strip()
                ]
                matched_title = find_similar_existing_title(title, existing_titles, threshold=0.58)
                if matched_title:
                    self._send_json(
                        {
                            "error": f"检测到高度相似的已有选题（撞题拦截）：《{matched_title}》",
                            "code": "similar_topic_blocked",
                            "matched_title": matched_title,
                        },
                        HTTPStatus.CONFLICT,
                    )
                    return

        requested_dry_run = bool(body.get("dry_run", False))
        no_png = bool(body.get("no_png", False))
        has_real_key = _has_effective_llm_key()

        effective_dry_run = requested_dry_run
        notice = ""
        if not requested_dry_run and not has_real_key:
            effective_dry_run = True
            notice = "未检测到有效大模型密钥或统一网关授权码，已自动使用去 AI 味离线样板模式生成 4 平台差异化草稿"

        effective_no_png = no_png or requested_dry_run
        allowed_platforms, requested_extra_domestic, requested_globals = self._parse_requested_platforms(body)
        if allowed_platforms is not None and not allowed_platforms:
            self._send_json({"error": "请至少选择一个可用目标平台"}, HTTPStatus.BAD_REQUEST)
            return
        x_lang = "zh" if str(body.get("x_lang") or "en").strip().lower() == "zh" else "en"

        proj_out_dir = self.cfg.drafts_root / project_id
        effective_platforms = (
            list(allowed_platforms)
            if allowed_platforms is not None
            else (["xiaohongshu", "douyin", "wechat", "channels"] + requested_extra_domestic + requested_globals)
        )

        def _execute_benchmark(progress_cb: Any = None) -> dict[str, Any]:
            res = rewrite_article_to_four_platforms(
                source_title=title or url,
                source_url=url,
                source_account=resolved_source_account,
                out_dir=proj_out_dir,
                project_name=project["name"],
                product_brief=project.get("product_brief") or {},
                dry_run=effective_dry_run,
                no_png=effective_no_png,
                extra_redact_names=benchmark_redact_names,
                extra_domestic_platforms=requested_extra_domestic or None,
                global_platforms=requested_globals or None,
                x_lang=x_lang,
                progress_cb=progress_cb,
            )
            if progress_cb:
                progress_cb("正在入库多平台草稿并同步至「草稿发布」...", 95)
            created_drafts = self._register_bundle_drafts(
                project_id,
                Path(res["bundle_dir"]),
                source_type="benchmark_today",
                source_ref=url or title,
                allowed_platforms=allowed_platforms,
            )
            return {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "bundle_dir": res["bundle_dir"],
                "source_downloaded": res["source_downloaded"],
                "ai_flavor_report": res["ai_flavor_report"],
                "platforms_generated": [d.get("platform") for d in created_drafts],
                "created_drafts": created_drafts,
                "notice": notice,
            }

        if bool(body.get("async_job", False)):
            job, already_running = self.server.start_writing_job(
                project_id,
                kind="benchmark",
                title=title or url,
                dedup_key=f"benchmark:{url or title}",
                platforms=effective_platforms,
                fn=_execute_benchmark,
            )
            self._send_json(
                {
                    "ok": True,
                    "draft_only": DRAFT_ONLY,
                    "async_job": True,
                    "already_running": already_running,
                    "job": job,
                },
                HTTPStatus.OK if already_running else HTTPStatus.ACCEPTED,
            )
            return

        try:
            sync_res = _execute_benchmark()
        except Exception as exc:
            self._send_json({"error": f"洗稿生成失败: {exc}"}, HTTPStatus.BAD_GATEWAY)
            return

        self._send_json(sync_res, HTTPStatus.OK)

    def _handle_hot_trends_generate(self, project_id: str, body: dict[str, Any]) -> None:
        title = str(body.get("title") or "").strip()
        url = str(body.get("url") or "").strip()
        source = str(body.get("source") or "").strip()
        angle_suggestion = str(body.get("angle_suggestion") or "").strip()
        if not title:
            self._send_json({"error": "请提供要结合生成草稿的热点标题"}, HTTPStatus.BAD_REQUEST)
            return
        if url and not is_safe_public_http_url(url):
            self._send_json(
                {"error": "仅允许公开的 http:// 或 https:// 热点链接，已拦截本机/内网或非法地址"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            own_project_name = str(project.get("name") or "").strip()
            benchmark_redact_names = self._collect_project_benchmark_redact_names(
                store, project_id, own_project_name, project=project
            )
            gen_hot_urls, gen_hot_titles = self._collect_generated_hot_trend_keys(store, project_id)

        # 1) Block duplicate click while already generating in background
        dedup_key = f"hot:{url or title}"
        active_existing = self.server.find_active_writing_job(
            project_id,
            dedup_key=dedup_key,
            title=title,
            kind="hot_trend",
        )
        if active_existing is not None:
            if bool(body.get("async_job", False)):
                self._send_json(
                    {
                        "ok": True,
                        "draft_only": DRAFT_ONLY,
                        "async_job": True,
                        "already_running": True,
                        "job": active_existing,
                    },
                    HTTPStatus.OK,
                )
            else:
                self._send_json(
                    {
                        "error": "该热点新闻正在后台生成中，请勿重复点击",
                        "code": "hot_trend_generating",
                        "job": active_existing,
                    },
                    HTTPStatus.CONFLICT,
                )
            return

        # 2) Block re-generating a hot trend that already produced drafts (prevent duplicate spend)
        force = bool(body.get("force", False))
        if not force and (
            (url and self._norm_hot_key(url) in gen_hot_urls)
            or (self._norm_hot_key(title) in gen_hot_titles)
        ):
            self._send_json(
                {
                    "error": "该热点新闻已经生成过草稿，已自动拦截防止重复生成（请前往「草稿发布」查看）",
                    "code": "duplicate_hot_trend",
                },
                HTTPStatus.CONFLICT,
            )
            return

        brief = project.get("product_brief") or {}
        intro_text = str(brief.get("intro") or brief.get("positioning") or "").strip()
        raw_kw = brief.get("keywords")
        if isinstance(raw_kw, list):
            kw_text = "、".join(str(k).strip() for k in raw_kw if str(k).strip())
        else:
            kw_text = str(raw_kw or "").strip()

        body_parts = [f"今日热点标题：{title}"]
        if source:
            body_parts.append(f"热点来源：{source}")
        if angle_suggestion:
            body_parts.append(f"结合当前项目的推荐切入点：{angle_suggestion}")
        if intro_text:
            body_parts.append(f"当前项目与产品介绍：{intro_text}")
        if kw_text:
            body_parts.append(f"项目关注关键词：{kw_text}")
        body_parts.append(
            f"写作要求：请紧扣该热点事件与「{own_project_name or project_id}」的真实用户场景进行自然切入与原创深度拆解，输出适配各平台语境的差异化草稿，避免生硬硬广。"
        )
        source_body = "\n".join(body_parts)

        requested_dry_run = bool(body.get("dry_run", False))
        no_png = bool(body.get("no_png", False))
        has_real_key = _has_effective_llm_key()

        effective_dry_run = requested_dry_run
        notice = ""
        if not requested_dry_run and not has_real_key:
            effective_dry_run = True
            notice = "未检测到有效大模型密钥或统一网关授权码，已自动使用去 AI 味离线样板模式生成多平台差异化草稿"

        effective_no_png = no_png or effective_dry_run
        allowed_platforms, requested_extra_domestic, requested_globals = self._parse_requested_platforms(body)
        if allowed_platforms is not None and not allowed_platforms:
            self._send_json({"error": "请至少选择一个可用目标平台"}, HTTPStatus.BAD_REQUEST)
            return
        x_lang = "zh" if str(body.get("x_lang") or "en").strip().lower() == "zh" else "en"

        proj_out_dir = self.cfg.drafts_root / project_id
        effective_platforms = (
            list(allowed_platforms)
            if allowed_platforms is not None
            else (["xiaohongshu", "douyin", "wechat", "channels"] + requested_extra_domestic + requested_globals)
        )

        def _execute_hot_trend(progress_cb: Any = None) -> dict[str, Any]:
            res = rewrite_article_to_four_platforms(
                source_title=title,
                source_url=url,
                source_account="",
                out_dir=proj_out_dir,
                project_name=project["name"],
                product_brief=brief,
                source_body=source_body,
                dry_run=effective_dry_run,
                no_png=effective_no_png,
                hot_trends=[title],
                extra_redact_names=benchmark_redact_names,
                extra_domestic_platforms=requested_extra_domestic or None,
                global_platforms=requested_globals or None,
                x_lang=x_lang,
                progress_cb=progress_cb,
            )
            if progress_cb:
                progress_cb("正在将热点草稿写入数据库并同步至「草稿发布」...", 95)
            created_drafts = self._register_bundle_drafts(
                project_id,
                Path(res["bundle_dir"]),
                source_type="hot_trend",
                source_ref=url or title,
                allowed_platforms=allowed_platforms,
            )
            return {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "source_type": "hot_trend",
                "title": title,
                "dry_run": effective_dry_run,
                "no_png": effective_no_png,
                "bundle_dir": res["bundle_dir"],
                "platforms_generated": [d.get("platform") for d in created_drafts],
                "ai_flavor_report": res.get("ai_flavor_report") or {},
                "created_drafts": created_drafts,
                "notice": notice,
            }

        if bool(body.get("async_job", False)):
            job, already_running = self.server.start_writing_job(
                project_id,
                kind="hot_trend",
                title=title,
                dedup_key=f"hot:{url or title}",
                platforms=effective_platforms,
                fn=_execute_hot_trend,
            )
            self._send_json(
                {
                    "ok": True,
                    "draft_only": DRAFT_ONLY,
                    "async_job": True,
                    "already_running": already_running,
                    "job": job,
                },
                HTTPStatus.OK if already_running else HTTPStatus.ACCEPTED,
            )
            return

        try:
            sync_res = _execute_hot_trend()
        except Exception as exc:
            self._send_json({"error": f"热点结合草稿生成失败: {exc}"}, HTTPStatus.BAD_GATEWAY)
            return

        self._send_json(sync_res, HTTPStatus.OK)

    def _handle_weekly_generate(self, project_id: str, body: dict[str, Any]) -> None:
        dry_run = bool(body.get("dry_run", True))
        days = max(1, int(body.get("days", 7)))
        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return

        sources_example = self.cfg.repo_root / "content" / "topic_sources.example.json"
        sources_data = (
            json.loads(sources_example.read_text(encoding="utf-8"))
            if sources_example.is_file()
            else {}
        )
        # Overlay project's product_brief into brand
        brief = project.get("product_brief") or {}
        merged_brand = {**(sources_data.get("brand") or {}), **brief, "name": project["name"]}
        sources_data["brand"] = merged_brand

        proj_dir = self.cfg.drafts_root / project_id
        proj_dir.mkdir(parents=True, exist_ok=True)
        sources_file = proj_dir / "_sources_runtime.json"
        sources_file.write_text(
            json.dumps(sources_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        out_path = proj_dir / "weekly_topics.json"
        res = run_weekly_planner(
            sources_path=sources_file,
            out_path=out_path,
            days=days,
            dry_run=dry_run,
            notify_wecom=False,
        )
        self._send_json({"project_id": project_id, "dry_run": dry_run, "result": res})

    def _handle_drafts_generate(self, project_id: str, body: dict[str, Any]) -> None:
        dry_run = bool(body.get("dry_run", True))
        no_png = bool(body.get("no_png", dry_run))
        topic_id = body.get("topic_id") or None
        source_type = str(body.get("source_type") or "weekly_topic")
        if source_type not in ("hot_trend", "benchmark_today", "benchmark_history", "weekly_topic"):
            source_type = "weekly_topic"

        with ProjectStore(self.cfg.db_path) as store:
            project = store.get_project(project_id)
            if not project:
                self._send_json({"error": f"Project not found: {project_id}"}, HTTPStatus.NOT_FOUND)
                return
            gen_weekly_map = (
                self._collect_generated_weekly_topic_ids(store, project_id)
                if source_type == "weekly_topic" and topic_id
                else {}
            )

        weekly_topics_path = self.cfg.drafts_root / project_id / "weekly_topics.json"
        topics_path = (
            weekly_topics_path
            if weekly_topics_path.is_file()
            else (self.cfg.repo_root / "content" / "topics.example.json")
        )
        proj_out_dir = self.cfg.drafts_root / project_id
        allowed_platforms, requested_extra_domestic, requested_globals = self._parse_requested_platforms(body)
        if allowed_platforms is not None and not allowed_platforms:
            self._send_json({"error": "请至少选择一个可用目标平台"}, HTTPStatus.BAD_REQUEST)
            return
        x_lang = "zh" if str(body.get("x_lang") or "en").strip().lower() == "zh" else "en"
        effective_platforms = (
            list(allowed_platforms)
            if allowed_platforms is not None
            else (["xiaohongshu", "douyin", "wechat", "channels"] + requested_extra_domestic + requested_globals)
        )
        force = bool(body.get("force", False))
        if source_type == "weekly_topic" and topic_id and not force:
            existing_plats = gen_weekly_map.get(str(topic_id).strip(), set())
            overlap = sorted(existing_plats & set(effective_platforms))
            if overlap:
                self._send_json(
                    {
                        "error": f"本周选题（{topic_id}）已生成过草稿，请直接前往「草稿发布」查看，勿重复生成",
                        "code": "duplicate_weekly_topic",
                        "topic_id": str(topic_id),
                        "existing_platforms": sorted(existing_plats),
                    },
                    HTTPStatus.CONFLICT,
                )
                return

        def _execute_weekly_draft(progress_cb: Any = None) -> dict[str, Any]:
            if requested_extra_domestic or requested_globals:
                topics_data = (
                    json.loads(topics_path.read_text(encoding="utf-8"))
                    if topics_path.is_file()
                    else {}
                )
                topics_list = topics_data.get("topics") or []
                selected_topic = next(
                    (t for t in topics_list if topic_id and str(t.get("id") or "") == str(topic_id)),
                    topics_list[0] if topics_list else {},
                )
                resolved_tid = str(selected_topic.get("id") or topic_id or "weekly-topic")
                t_title = str(selected_topic.get("title") or resolved_tid).strip()
                t_angle = str(selected_topic.get("angle") or "").strip()
                t_cta = str(selected_topic.get("cta_hint") or "").strip()
                brief = project.get("product_brief") or {}
                intro_text = str(brief.get("intro") or brief.get("positioning") or "").strip()
                body_lines = [f"本周选题标题：{t_title}"]
                if t_angle:
                    body_lines.append(f"切入角度：{t_angle}")
                if t_cta:
                    body_lines.append(f"互动引导：{t_cta}")
                if intro_text:
                    body_lines.append(f"项目背景：{intro_text}")
                effective_dry_run = dry_run or (not _has_effective_llm_key())
                res = rewrite_article_to_four_platforms(
                    source_title=t_title,
                    source_url="",
                    source_account="",
                    out_dir=proj_out_dir,
                    project_name=project["name"],
                    product_brief=brief,
                    source_body="\n".join(body_lines),
                    dry_run=effective_dry_run,
                    no_png=no_png or effective_dry_run,
                    extra_domestic_platforms=requested_extra_domestic or None,
                    global_platforms=requested_globals or None,
                    x_lang=x_lang,
                    progress_cb=progress_cb,
                )
                if progress_cb:
                    progress_cb("正在将本周选题草稿同步入库...", 95)
                created_records = self._register_bundle_drafts(
                    project_id,
                    Path(res["bundle_dir"]),
                    source_type=source_type,
                    source_ref=resolved_tid,
                    allowed_platforms=allowed_platforms,
                )
                return {
                    "project_id": project_id,
                    "bundle_dir": res["bundle_dir"],
                    "topic_id": resolved_tid,
                    "platforms_generated": [d.get("platform") for d in created_records],
                    "created_drafts": created_records,
                }

            if progress_cb:
                progress_cb("正在生成本周选题多平台草稿...", 35)
            effective_dry_run = dry_run or (not _has_effective_llm_key())
            res = run_daily_pipeline(
                topics_path=topics_path,
                topic_id=topic_id,
                out_dir=proj_out_dir,
                dry_run=effective_dry_run,
                no_png=no_png or effective_dry_run,
                notify_wecom=False,
            )
            if progress_cb:
                progress_cb("正在同步入库草稿...", 90)
            bundle_dir = Path(res["bundle_dir"])
            created_records = self._register_bundle_drafts(
                project_id,
                bundle_dir,
                source_type=source_type,
                source_ref=str(res["topic_id"]),
                allowed_platforms=allowed_platforms,
            )
            return {
                "project_id": project_id,
                "bundle_dir": res["bundle_dir"],
                "topic_id": res["topic_id"],
                "platforms_generated": [d.get("platform") for d in created_records],
                "created_drafts": created_records,
            }

        if bool(body.get("async_job", False)):
            job_title = str(body.get("topic_title") or topic_id or "本周选题草稿").strip()
            job, already_running = self.server.start_writing_job(
                project_id,
                kind="weekly_topic",
                title=job_title,
                dedup_key=f"weekly:{topic_id or job_title}",
                platforms=effective_platforms,
                fn=_execute_weekly_draft,
            )
            self._send_json(
                {
                    "ok": True,
                    "draft_only": DRAFT_ONLY,
                    "async_job": True,
                    "already_running": already_running,
                    "job": job,
                },
                HTTPStatus.OK if already_running else HTTPStatus.ACCEPTED,
            )
            return

        sync_res = _execute_weekly_draft()
        self._send_json(sync_res, HTTPStatus.CREATED)

    def _handle_push_drafts(self, project_id: str, body: dict[str, Any]) -> None:
        if not DRAFT_ONLY:
            self._send_json({"error": "DRAFT_ONLY violated"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if not self.cfg.read_switch():
            self._send_json(
                {"error": "软开关已暂停 (config/enabled=0)，已拦截推送草稿箱操作"},
                HTTPStatus.CONFLICT,
            )
            return

        draft_dir = str(body.get("draft_dir") or "").strip()
        platforms = str(body.get("platforms") or "all").strip()
        if not draft_dir:
            self._send_json({"error": "缺少 draft_dir 参数"}, HTTPStatus.BAD_REQUEST)
            return

        proj_profile_root = self.cfg.profile_root / project_id
        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "push_to_draft_box.py"),
            "--draft-dir",
            draft_dir,
            "--platforms",
            platforms,
            "--profile-root",
            str(proj_profile_root),
            "--unified-browser",
            "--project",
            project_id,
            "--cdp-url",
            resolve_project_cdp_url(project_id),
            "--keep-open",
        ]
        proc = subprocess.Popen(cmd, cwd=str(self.cfg.repo_root))
        self._send_json(
            {
                "started": True,
                "pid": proc.pid,
                "draft_only": DRAFT_ONLY,
                "project_id": project_id,
                "profile_root": str(proj_profile_root),
                "message": "已在后台启动可视化草稿箱推送（仅存草稿·不自动发布）",
            },
            HTTPStatus.ACCEPTED,
        )


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    db_path: Path | str = Path("data/social_growth.db"),
    config_flag: Path | str = Path("config/enabled"),
    repo_root: Path | str = REPO_ROOT_DEFAULT,
    drafts_root: Path | str | None = None,
    media_root: Path | str | None = None,
    profile_root: Path | str | None = None,
) -> ConsoleHTTPServer:
    root = Path(repo_root).resolve()
    cfg = ConsoleConfig(
        repo_root=root,
        db_path=Path(db_path) if Path(db_path).is_absolute() else root / db_path,
        config_flag=Path(config_flag) if Path(config_flag).is_absolute() else root / config_flag,
        drafts_root=Path(drafts_root) if drafts_root else root / "drafts",
        media_root=Path(media_root) if media_root else root / "media",
        profile_root=Path(profile_root) if profile_root else root / "data" / "browser_profiles",
        ui_html_path=SCRIPT_DIR / "web_ui" / "index.html",
    )
    cfg.ensure_seeded()
    return ConsoleHTTPServer((host, port), cfg)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Social Growth local multi-project Web Console (loopback-only)."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    parser.add_argument("--db", default="data/social_growth.db", help="SQLite DB path")
    parser.add_argument("--config-flag", default="config/enabled", help="Soft switch file path")
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Explicitly allow binding a non-loopback address (not recommended)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.host not in LOOPBACK_HOSTS and not args.allow_non_loopback:
        print(
            f"[SG-16] ERROR: 安全红线禁止绑定非回环地址 {args.host!r}，请使用 127.0.0.1。",
            file=sys.stderr,
        )
        return 2

    srv = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        config_flag=args.config_flag,
    )
    actual_host, actual_port = srv.server_address[:2]
    print(f"[SG-16] Social Growth 项目增长台已启动: http://{actual_host}:{actual_port} (DRAFT_ONLY=True)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[SG-16] Shutting down console...")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
