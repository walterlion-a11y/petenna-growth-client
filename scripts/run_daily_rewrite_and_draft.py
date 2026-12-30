#!/usr/bin/env python3
"""Daily unattended automation pipeline:
Fetch benchmark articles -> Download & anti-AI 4-platform rewrite -> Save to draft boxes -> WeCom daily report.

Pure Python 3 stdlib CLI.
STRICT SAFETY INVARIANTS:
- DRAFT_ONLY = True (only saves drafts via push_to_draft_box.py; NEVER auto-publishes).
- Mandatory soft-switch guard: exits 0 immediately when config/enabled == "0".
- Failure isolation: single article or platform failure is logged and never aborts the run.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_REAL_TIME_SLEEP = time.sleep

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from benchmark_fetcher import (  # noqa: E402
    _build_dry_run_items,
    build_public_search_rss_url,
    fetch_account_feed,
    ingest_benchmark_items,
)
from generate_daily_drafts import resolve_llm_credentials, send_wecom_notification  # noqa: E402
from project_store import ProjectStore, find_similar_existing_title  # noqa: E402
from rewrite_engine import (  # noqa: E402
    generate_original_to_platforms,
    propose_autonomous_daily_original,
    rewrite_article_to_four_platforms,
)
from unified_browser import resolve_account_cdp_url  # noqa: E402


DRAFT_ONLY = True
ALL_PLATFORMS = ("xiaohongshu", "douyin", "wechat", "channels")
MAX_UNLIMITED_ARTICLES_CAP = 50
PENDING_PUSH_STATUSES = ("draft_generated", "pending_upload", "needs_review")
PLATFORM_CN_LABELS = {
    "xiaohongshu": "小红书",
    "douyin": "抖音",
    "wechat": "微信公众号",
    "channels": "微信视频号",
}


def resolve_target_published_date(date_filter: str, today: dt.date) -> str | None:
    """Resolve --published-date-filter ('yesterday'|'today'|'all'|'YYYY-MM-DD') into YYYY-MM-DD or None."""
    cleaned = (date_filter or "").strip().lower()
    if cleaned in ("", "all"):
        return None
    if cleaned == "yesterday":
        return (today - dt.timedelta(days=1)).isoformat()
    if cleaned == "today":
        return today.isoformat()
    # Validate strict YYYY-MM-DD
    parsed = dt.date.fromisoformat(cleaned)
    return parsed.isoformat()


def resolve_target_published_dates(date_filter: str, today: dt.date) -> set[str] | None:
    """Resolve --published-date-filter ('recent2d'|'yesterday'|'today'|'all'|'YYYY-MM-DD') into set[str] or None."""
    cleaned = (date_filter or "").strip().lower()
    if cleaned in ("", "all"):
        return None
    if cleaned == "recent2d":
        return {today.isoformat(), (today - dt.timedelta(days=1)).isoformat()}
    if cleaned == "today":
        return {today.isoformat()}
    if cleaned == "yesterday":
        return {(today - dt.timedelta(days=1)).isoformat()}
    parsed = dt.date.fromisoformat(cleaned)
    return {parsed.isoformat()}


def filter_items_by_published_date(
    raw_items: list[dict[str, Any]],
    target_dates: str | set[str] | None,
) -> list[dict[str, Any]]:
    """Filter raw feed items strictly to `target_dates` (YYYY-MM-DD or set[str]) and deduplicate by url/title."""
    if target_dates is None:
        return list(raw_items)
    allowed_dates = {target_dates} if isinstance(target_dates, str) else set(target_dates)
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        pub = str(item.get("published_date") or "").strip()
        if pub not in allowed_dates:
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not title and not url:
            continue
        if (url and url in seen_urls) or (title and title in seen_titles):
            continue
        if url:
            seen_urls.add(url)
        if title:
            seen_titles.add(title)
        out.append(item)
    return out


def find_pending_push_bundles(
    drafts: list[dict[str, Any]],
    target_platforms: list[str],
) -> list[dict[str, Any]]:
    """Group existing local draft bundles that still have unfinished target platforms to push."""
    target_set = set(target_platforms)
    grouped: dict[str, dict[str, str]] = {}
    order: list[str] = []
    for d in drafts or []:
        if not isinstance(d, dict):
            continue
        draft_dir = str(d.get("draft_dir") or "").strip()
        if not draft_dir or not Path(draft_dir).is_dir():
            continue
        plat = str(d.get("platform") or "").strip().lower()
        status = str(d.get("status") or "").strip().lower()
        if plat not in target_set or status not in PENDING_PUSH_STATUSES:
            continue
        draft_id = str(d.get("id") or "").strip()
        if not draft_id:
            continue
        if draft_dir not in grouped:
            grouped[draft_dir] = {}
            order.append(draft_dir)
        if plat not in grouped[draft_dir]:
            grouped[draft_dir][plat] = draft_id

    bundles: list[dict[str, Any]] = []
    for draft_dir in order:
        ids_by_plat = grouped[draft_dir]
        ordered_plats = [p for p in target_platforms if p in ids_by_plat]
        if ordered_plats:
            bundles.append(
                {
                    "draft_dir": draft_dir,
                    "platforms": ordered_plats,
                    "draft_ids_by_platform": ids_by_plat,
                }
            )
    return bundles


def parse_push_results_from_stdout(stdout_text: str) -> list[dict[str, Any]]:
    """Parse platform push result list from push_to_draft_box.py stdout (tolerates log lines)."""
    raw = stdout_text or ""
    decoder = json.JSONDecoder()
    found_results: list[dict[str, Any]] = []
    idx = 0
    length = len(raw)
    while idx < length:
        ch = raw[idx]
        if ch in ("{", "["):
            try:
                obj, end_idx = decoder.raw_decode(raw, idx)
            except ValueError:
                idx += 1
                continue
            if isinstance(obj, dict) and isinstance(obj.get("results"), list):
                found_results = [r for r in obj["results"] if isinstance(r, dict)]
            elif isinstance(obj, list) and obj and all(isinstance(r, dict) and "platform" in r for r in obj):
                found_results = obj
            idx = max(idx + 1, end_idx)
        else:
            idx += 1
    return found_results


def build_wecom_daily_markdown(summary: dict[str, Any]) -> str:
    """Format daily WeCom Markdown report, calling out any expired-login platforms."""
    today_str = summary.get("date", "")
    project_id = summary.get("project_id", "")
    fetched = int(summary.get("fetched_count") or 0)
    rewritten = int(summary.get("rewritten_count") or 0)
    created = int(summary.get("created_drafts_count") or 0)
    ai_clean = int(summary.get("ai_clean_platforms") or 0)
    ai_total = int(summary.get("ai_total_platforms") or 0)
    pushed = int(summary.get("pushed_draft_count") or 0)
    resumed_pushed = int(summary.get("resumed_pushed_count") or 0)
    skipped_similar = int(summary.get("skipped_similar_count") or 0)
    errors = summary.get("errors") or []
    needs_login = summary.get("needs_login_platforms") or []
    date_filter = summary.get("published_date_filter") or "all"
    target_pub = summary.get("target_published_date") or "不限"
    plats = summary.get("platforms") or list(ALL_PLATFORMS)
    plat_labels = "、".join(PLATFORM_CN_LABELS.get(p, p) for p in plats)

    pushed_line = f"- **已自动存入平台草稿箱**：{pushed} 条"
    if resumed_pushed > 0:
        pushed_line += f"（其中断点续推补齐 {resumed_pushed} 条）"

    lines = [
        f"### 📬 Social Growth 每日自动洗稿存草稿日报（{today_str}）",
        f"> **项目**：`{project_id}` | **目标平台**：{plat_labels} | **安全模式**：仅存草稿·绝不自动发布",
        f"- **发布日期筛选**：`{date_filter}`（目标日期：`{target_pub}`）",
        f"- **今日新拉取对标文章**：{fetched} 篇",
        f"- **自动去 AI 味洗稿完成**：{rewritten} 篇（共生成 {created} 条 4 平台草稿）",
        f"- **去 AI 味自检全净率**：{ai_clean}/{ai_total} 平台",
        pushed_line,
        f"- **跨账号撞题防重跳过**：{skipped_similar} 篇",
        f"- **异常记录数**：{len(errors)} 条",
    ]
    if summary.get("backlog_paused"):
        lines.append(
            f"- **智能省流**：待发草稿已储备 {int(summary.get('pending_topic_count') or 0)} 篇"
            f"（≥ 水位线 {int(summary.get('pending_backlog_cap') or 0)} 篇），本轮已自动暂停 AI 洗稿省积分"
        )
    dispatches = summary.get("account_dispatches") or []
    has_non_default_dispatch = any(
        isinstance(d, dict) and str(d.get("account_id") or "default").strip().lower() not in ("", "default")
        for d in dispatches
    )
    if has_non_default_dispatch:
        by_plat_counts: dict[str, dict[str, int]] = {}
        for d in dispatches:
            if not isinstance(d, dict):
                continue
            plat_k = str(d.get("platform") or "").strip().lower()
            disp_name = str(d.get("display_name") or d.get("account_id") or "默认主号").strip()
            if not plat_k:
                continue
            by_plat_counts.setdefault(plat_k, {})
            by_plat_counts[plat_k][disp_name] = by_plat_counts[plat_k].get(disp_name, 0) + 1
        dispatch_parts = [
            f"{PLATFORM_CN_LABELS.get(pk, pk)}("
            + "、".join(f"{nm}×{cnt}" for nm, cnt in cmap.items())
            + ")"
            for pk, cmap in by_plat_counts.items()
        ]
        if dispatch_parts:
            lines.append(f"- **矩阵分发明细**：{'；'.join(dispatch_parts)}")
    if needs_login:
        labels = "、".join(PLATFORM_CN_LABELS.get(p, p) for p in needs_login)
        lines.append(
            f"> ⚠️ 以下平台登录态已过期，已自动跳过不卡顿，请打开 http://127.0.0.1:8787 重新扫码：{labels}"
        )
    audit_summary = summary.get("audit_summary")
    if isinstance(audit_summary, dict) and audit_summary.get("markdown"):
        lines.append("\n" + str(audit_summary["markdown"]))
    lines.append("\n👉 请打开本地控制台检查并人工确认发布：http://127.0.0.1:8787")
    lines.append("📱 微信公众号免扫电脑码快捷发表：管理员直接在手机打开官方「订阅号助手」App → 草稿箱 → 一键点发表。")
    return "\n".join(lines)


build_daily_wecom_markdown = build_wecom_daily_markdown


def _is_soft_switch_paused(config_flag: Path | str) -> bool:
    flag_path = Path(config_flag)
    if not flag_path.is_file():
        return False
    return flag_path.read_text(encoding="utf-8").strip() == "0"


def _parse_hhmm(value: str | None) -> dt.time | None:
    raw = str(value or "").strip()
    if not raw or ":" not in raw:
        return None
    parts = raw.split(":", 1)
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return dt.time(hour=hh, minute=mm)


def is_within_active_window(
    now_time: dt.time,
    window_start: str | None,
    window_end: str | None,
) -> bool:
    """Return True when now_time falls inside [window_start, window_end] (inclusive)."""
    start_t = _parse_hhmm(window_start)
    end_t = _parse_hhmm(window_end)
    if start_t is None or end_t is None:
        return True
    cur = dt.time(hour=now_time.hour, minute=now_time.minute)
    if start_t <= end_t:
        return start_t <= cur <= end_t
    return cur >= start_t or cur <= end_t


def _register_rewritten_bundle(
    store: ProjectStore,
    project_id: str,
    bundle_dir: Path,
    *,
    source_ref: str,
) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []
    specs = (
        ("xiaohongshu", "xiaohongshu/post.json", ("xiaohongshu/cards/card_01.png", "xiaohongshu/cards/card_01.html")),
        ("douyin", "douyin/post.json", ("douyin/cards/card_01.png", "douyin/cards/card_01.html")),
        ("wechat", "wechat/meta.json", ("wechat/cover.png", "wechat/cover.html")),
        ("channels", "channels/post.json", ("channels/cards/card_01.png", "channels/cards/card_01.html")),
    )
    for plat, meta_rel, cover_cands in specs:
        meta_path = bundle_dir / meta_rel
        meta_obj = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
        title = str(meta_obj.get("title") or source_ref)
        warnings_count = len(meta_obj.get("compliance_warnings") or [])
        cover_path = ""
        for cand in cover_cands:
            cpath = bundle_dir / cand
            if cpath.is_file():
                cover_path = str(cpath)
                break
        rec = store.create_draft_record(
            project_id,
            source_type="benchmark_today",
            source_ref=source_ref,
            platform=plat,
            title=title,
            status="needs_review" if warnings_count > 0 else "draft_generated",
            draft_dir=str(bundle_dir),
            cover_path=cover_path,
            warnings_count=warnings_count,
        )
        created.append(rec)
    return created


def _normalize_platforms(raw_platforms: str) -> list[str]:
    text = (raw_platforms or "").strip().lower()
    if not text or text == "all":
        return list(ALL_PLATFORMS)
    out = [p.strip() for p in text.split(",") if p.strip() in ALL_PLATFORMS]
    return out or list(ALL_PLATFORMS)


def _maybe_sleep(seconds: float, *, dry_run: bool) -> None:
    if dry_run or seconds <= 0:
        return
    if "unittest" in sys.modules and time.sleep is _REAL_TIME_SLEEP:
        return
    time.sleep(float(seconds))


def load_platform_cooldowns(cooldown_path: Path) -> dict[str, Any]:
    """Load persisted per-platform cooldown timestamps from JSON (pure stdlib)."""
    p = Path(cooldown_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_platform_cooldowns(cooldown_path: Path, data: dict[str, Any]) -> None:
    """Persist per-platform cooldown state to JSON."""
    p = Path(cooldown_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def filter_active_platforms_by_cooldown(
    platforms: list[str],
    cooldowns: dict[str, Any],
    *,
    now_ts: float | None = None,
) -> tuple[list[str], list[str]]:
    """Split platforms into (allowed_platforms, skipped_by_cooldown) based on until_ts."""
    now = time.time() if now_ts is None else float(now_ts)
    allowed: list[str] = []
    skipped: list[str] = []
    for plat in platforms:
        entry = cooldowns.get(plat)
        until_ts = float(entry.get("until_ts", 0.0)) if isinstance(entry, dict) else 0.0
        if until_ts > now:
            skipped.append(plat)
        else:
            allowed.append(plat)
    return allowed, skipped


def record_platform_cooldown(
    cooldowns: dict[str, Any],
    platform: str,
    *,
    reason: str,
    cooldown_hours: float = 4.0,
    now_ts: float | None = None,
) -> None:
    """Record a cooldown circuit-breaker window for a single platform or matrix account key."""
    now = time.time() if now_ts is None else float(now_ts)
    hours = max(0.0, float(cooldown_hours))
    cooldowns[platform] = {
        "reason": str(reason or "cooldown"),
        "recorded_at": now,
        "until_ts": now + hours * 3600.0,
        "cooldown_hours": hours,
    }


def _is_cooldown_key_active(cooldowns: dict[str, Any], key: str, now: float) -> bool:
    entry = cooldowns.get(key)
    until_ts = float(entry.get("until_ts", 0.0)) if isinstance(entry, dict) else 0.0
    return until_ts > now


def pick_next_matrix_account_for_platform(
    platform: str,
    accounts: list[dict[str, Any]],
    pushed_by_account: dict[tuple[str, str], int],
    cooldowns: dict[str, Any],
    *,
    cursor_idx: int = 0,
    now_ts: float | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Round-robin pick the next enabled matrix account with remaining quota and no active cooldown."""
    plat = (platform or "").strip().lower()
    now = time.time() if now_ts is None else float(now_ts)
    enabled_accounts = [
        acc
        for acc in (accounts or [])
        if isinstance(acc, dict)
        and str(acc.get("platform") or "").strip().lower() == plat
        and bool(acc.get("enabled", True))
    ]
    if not enabled_accounts:
        return None, cursor_idx

    total = len(enabled_accounts)
    start = int(cursor_idx) % total
    for offset in range(total):
        idx = (start + offset) % total
        acc = enabled_accounts[idx]
        aid = str(acc.get("account_id") or "default").strip().lower() or "default"
        lim = int(acc.get("daily_limit", 1))
        pushed = int(pushed_by_account.get((plat, aid), 0))
        if pushed >= lim:
            continue
        cd_key = plat if aid == "default" else f"{plat}:{aid}"
        if _is_cooldown_key_active(cooldowns, cd_key, now):
            continue
        return acc, (idx + 1) % total
    return None, cursor_idx


def _ensure_short_video_before_push(
    bundle_dir: Path,
    platforms_list: list[str],
    errors: list[str],
    *,
    video_mode: str = "story_broll",
) -> None:
    """Auto-synthesize single-voice short_video.mp4 when pushing to douyin/channels if missing."""
    if not any(p in ("douyin", "channels") for p in platforms_list):
        return
    mp4_path = bundle_dir / "video" / "short_video.mp4"
    if mp4_path.is_file() and mp4_path.stat().st_size > 0:
        return
    try:
        import video_maker  # noqa: E402

        res = video_maker.generate_short_video_for_bundle(
            bundle_dir,
            video_mode=video_mode,
            dialogue=False,
            dry_run=False,
        )
        if not res.get("ok"):
            errors.append(f"video[{bundle_dir.name}]: {res.get('error') or res.get('status')}")
    except Exception as exc:
        errors.append(f"video[{bundle_dir.name}]: {exc}")


def _run_push_bundle_subprocess(
    *,
    bundle_dir: Path,
    platforms_list: list[str],
    profile_root: Path | str,
    project_id: str,
    needs_login_platforms: list[str],
    errors: list[str],
    video_mode: str = "story_broll",
    cdp_url: str | None = None,
) -> tuple[set[str], list[dict[str, Any]]]:
    """Push a single bundle to specified platforms via push_to_draft_box.py (--non-interactive, DRAFT_ONLY)."""
    _ensure_short_video_before_push(bundle_dir, platforms_list, errors, video_mode=video_mode)
    cmd = [
        sys.executable,
        str(SCRIPT_DIR / "push_to_draft_box.py"),
        "--draft-dir",
        str(bundle_dir),
        "--platforms",
        ",".join(platforms_list),
        "--profile-root",
        str(Path(profile_root) / project_id),
        "--unified-browser",
        "--project",
        project_id,
        "--non-interactive",
    ]
    if cdp_url is not None and str(cdp_url).strip():
        cmd.extend(["--cdp-url", str(cdp_url).strip()])
    push_results: list[dict[str, Any]] = []
    saved_plats: set[str] = set()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        push_results = parse_push_results_from_stdout(proc.stdout)
        status_by_plat = {
            str(r.get("platform") or "").strip().lower(): str(r.get("status") or "").strip().lower()
            for r in push_results
        }
        saved_plats = {p for p, st in status_by_plat.items() if st == "draft_saved"}
        for p, st in status_by_plat.items():
            if st == "douyin_slot_occupied":
                # Single-slot protection: keep queued locally, never mark error or in_draft_box
                continue
            if st == "login_required" and p not in needs_login_platforms:
                needs_login_platforms.append(p)
            elif st in ("failed", "incomplete_cover", "upload_unverified", "save_unverified"):
                errors.append(f"push[{bundle_dir.name}/{p}]: {st}")
        if not saved_plats and proc.returncode != 0 and not push_results:
            errors.append(
                f"push[{bundle_dir.name}]: rc={proc.returncode} {proc.stderr.strip()[:160]}"
            )
    except Exception as exc:
        errors.append(f"push[{bundle_dir.name}]: {exc}")
    return saved_plats, push_results


def run_daily_automation(
    *,
    project_id: str = "petenna",
    db_path: Path | str = Path("data/social_growth.db"),
    config_flag: Path | str = Path("config/enabled"),
    drafts_root: Path | str = Path("drafts"),
    profile_root: Path | str = Path("data/browser_profiles"),
    max_articles: int = 3,
    platforms: str = "xiaohongshu,douyin,wechat,channels",
    published_date_filter: str = "all",
    video_mode: str = "story_broll",
    push_draft_box: bool = False,
    dry_run: bool = False,
    no_png: bool = False,
    notify_wecom: bool = False,
    today: dt.date | None = None,
    jitter_min_seconds: int = 240,
    jitter_max_seconds: int = 720,
    max_pushes_per_run: int = 3,
    min_push_delay_seconds: int = 45,
    max_push_delay_seconds: int = 120,
    cooldown_hours: float = 4.0,
    cooldown_path: Path | str | None = None,
    prebuild_all_videos: bool = False,
    enable_autonomous_original: bool = True,
    max_pending_backlog: int | None = None,
    active_window_start: str | None = None,
    active_window_end: str | None = None,
    skip_window_check: bool = False,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Run the full daily benchmark -> rewrite -> optional draft-box push pipeline."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    ref_now = now_dt or dt.datetime.now()
    ref_today = today or ref_now.date()
    today_str = ref_today.isoformat()
    target_published_dates = resolve_target_published_dates(published_date_filter, ref_today)
    if target_published_dates is None:
        target_published_date: str | None = None
    elif len(target_published_dates) == 1:
        target_published_date = next(iter(target_published_dates))
    else:
        target_published_date = ",".join(sorted(target_published_dates))

    if _is_soft_switch_paused(config_flag):
        return {
            "ok": True,
            "skipped": True,
            "reason": "soft_switch_paused",
            "draft_only": DRAFT_ONLY,
            "project_id": project_id,
            "date": today_str,
            "published_date_filter": published_date_filter,
            "target_published_date": target_published_date,
            "target_published_dates": sorted(target_published_dates) if target_published_dates is not None else None,
            "video_mode": video_mode,
        }

    if (
        not skip_window_check
        and active_window_start
        and active_window_end
        and not is_within_active_window(ref_now.time(), active_window_start, active_window_end)
    ):
        return {
            "ok": True,
            "skipped": True,
            "reason": "outside_active_window",
            "active_window": f"{active_window_start}-{active_window_end}",
            "current_time": ref_now.strftime("%H:%M"),
            "draft_only": DRAFT_ONLY,
            "project_id": project_id,
            "date": today_str,
            "published_date_filter": published_date_filter,
            "target_published_date": target_published_date,
            "target_published_dates": sorted(target_published_dates) if target_published_dates is not None else None,
            "video_mode": video_mode,
        }

    target_platforms = _normalize_platforms(platforms)
    resolved_cooldown_path = (
        Path(cooldown_path) if cooldown_path is not None else Path(db_path).parent / "platform_cooldowns.json"
    )
    cooldowns = load_platform_cooldowns(resolved_cooldown_path)
    active_platforms, cooldown_skipped_platforms = filter_active_platforms_by_cooldown(
        target_platforms, cooldowns
    )
    if not dry_run and push_draft_box and int(jitter_max_seconds) > 0:
        j_max = max(0, int(jitter_max_seconds))
        j_min = max(0, min(int(jitter_min_seconds), j_max))
        _maybe_sleep(random.uniform(float(j_min), float(j_max)), dry_run=dry_run)

    raw_max = int(max_articles)
    cap = MAX_UNLIMITED_ARTICLES_CAP if raw_max <= 0 else min(raw_max, MAX_UNLIMITED_ARTICLES_CAP)
    push_budget = int(max_pushes_per_run)
    bundles_pushed_this_run = 0
    platform_failure_streaks: dict[str, int] = {}
    cooldowns_dirty = False

    def _apply_cooldown_from_results(
        results: list[dict[str, Any]],
        account_by_platform: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        nonlocal cooldowns_dirty
        for item in results:
            plat = str(item.get("platform") or "").strip().lower()
            st = str(item.get("status") or "").strip().lower()
            if not plat or st == "douyin_slot_occupied":
                continue
            acc = (account_by_platform or {}).get(plat)
            aid = (
                str(acc.get("account_id") or "default").strip().lower()
                if isinstance(acc, dict)
                else "default"
            ) or "default"
            cd_key = plat if aid == "default" else f"{plat}:{aid}"
            if st == "login_required":
                record_platform_cooldown(
                    cooldowns, cd_key, reason="login_required", cooldown_hours=cooldown_hours
                )
                cooldowns_dirty = True
            elif st in ("failed", "needs_manual_confirm"):
                platform_failure_streaks[cd_key] = platform_failure_streaks.get(cd_key, 0) + 1
                if platform_failure_streaks[cd_key] >= 2:
                    record_platform_cooldown(
                        cooldowns, cd_key, reason=f"consecutive_{st}", cooldown_hours=cooldown_hours
                    )
                    cooldowns_dirty = True
            elif st == "draft_saved":
                platform_failure_streaks[cd_key] = 0

    errors: list[str] = []
    fetch_summaries: list[dict[str, Any]] = []
    date_filtered_pool: list[dict[str, str]] = []
    total_fetched = 0
    account_dispatch_log: list[dict[str, Any]] = []

    with ProjectStore(db_path) as store:
        project = store.get_project(project_id)
        if not project:
            return {
                "ok": False,
                "skipped": False,
                "error": f"Project not found: {project_id}",
                "draft_only": DRAFT_ONLY,
                "project_id": project_id,
                "date": today_str,
            }

        daily_limits = store.get_daily_publish_limits(project_id)
        today_counts = store.count_today_pushed_by_platform(project_id, today_str=today_str)
        daily_limit_reached_set: set[str] = set()

        all_platform_accounts = store.list_platform_accounts(project_id)
        accounts_by_platform: dict[str, list[dict[str, Any]]] = {p: [] for p in ALL_PLATFORMS}
        for acc in all_platform_accounts:
            ap = str(acc.get("platform") or "").strip().lower()
            if ap in accounts_by_platform:
                accounts_by_platform[ap].append(acc)

        today_utc = dt.datetime.now(dt.timezone.utc).date().isoformat()
        pushed_by_account: dict[tuple[str, str], int] = {}
        for plat in ALL_PLATFORMS:
            plat_accts = accounts_by_platform.get(plat) or []
            for acc in plat_accts:
                aid = str(acc.get("account_id") or "default").strip().lower() or "default"
                cnt_local = store.count_today_pushed_by_account(project_id, plat, aid, utc_date=today_str)
                cnt_utc = (
                    store.count_today_pushed_by_account(project_id, plat, aid, utc_date=today_utc)
                    if (today is None and today_utc != today_str)
                    else cnt_local
                )
                cnt = max(cnt_local, cnt_utc)
                if aid == "default" and len(plat_accts) == 1:
                    cnt = max(int(today_counts.get(plat, 0)), cnt)
                pushed_by_account[(plat, aid)] = cnt

        # Re-evaluate platform-level cooldown skipping when non-default matrix accounts exist and are not cooled
        now_init = time.time()
        recomputed_active: list[str] = []
        recomputed_skipped: list[str] = []
        for plat in target_platforms:
            enabled_accts = [
                a for a in (accounts_by_platform.get(plat) or []) if bool(a.get("enabled", True))
            ]
            has_uncooled = any(
                not _is_cooldown_key_active(
                    cooldowns,
                    plat if (str(a.get("account_id") or "default").strip().lower() == "default")
                    else f"{plat}:{str(a.get('account_id') or '').strip().lower()}",
                    now_init,
                )
                for a in enabled_accts
            )
            if has_uncooled:
                recomputed_active.append(plat)
            else:
                recomputed_skipped.append(plat)
        active_platforms = recomputed_active
        cooldown_skipped_platforms = recomputed_skipped

        account_cursors: dict[str, int] = {p: 0 for p in ALL_PLATFORMS}

        def _platform_has_remaining_quota(plat: str) -> bool:
            enabled_accts = [
                a for a in (accounts_by_platform.get(plat) or []) if bool(a.get("enabled", True))
            ]
            if not enabled_accts:
                return False
            return any(
                int(
                    pushed_by_account.get(
                        (plat, str(a.get("account_id") or "default").strip().lower() or "default"), 0
                    )
                )
                < int(a.get("daily_limit", 1))
                for a in enabled_accts
            )

        def _filter_by_daily_limit(plats: list[str]) -> list[str]:
            allowed: list[str] = []
            for p in plats:
                if not _platform_has_remaining_quota(p):
                    daily_limit_reached_set.add(p)
                else:
                    allowed.append(p)
            return allowed

        daily_quota_completed = bool(active_platforms) and all(
            not _platform_has_remaining_quota(p) for p in active_platforms
        )
        if daily_quota_completed:
            daily_limit_reached_set.update(active_platforms)

        def _refresh_quota_completion() -> None:
            nonlocal daily_quota_completed
            for p in active_platforms:
                if not _platform_has_remaining_quota(p):
                    daily_limit_reached_set.add(p)
            if active_platforms and all(not _platform_has_remaining_quota(p) for p in active_platforms):
                daily_quota_completed = True

        def _dispatch_bundle_with_matrix(
            bundle_dir: Path,
            candidate_plats: list[str],
            draft_id_by_plat: dict[str, int],
        ) -> tuple[set[str], list[dict[str, Any]]]:
            nonlocal bundles_pushed_this_run
            selected_by_plat: dict[str, dict[str, Any]] = {}
            next_cursor_by_plat: dict[str, int] = {}
            for plat in candidate_plats:
                acc, next_cur = pick_next_matrix_account_for_platform(
                    plat,
                    accounts_by_platform.get(plat) or [],
                    pushed_by_account,
                    cooldowns,
                    cursor_idx=account_cursors.get(plat, 0),
                )
                if acc is None:
                    if not _platform_has_remaining_quota(plat):
                        daily_limit_reached_set.add(plat)
                    continue
                selected_by_plat[plat] = acc
                next_cursor_by_plat[plat] = next_cur

            if not selected_by_plat:
                return set(), []

            if bundles_pushed_this_run > 0 and max_push_delay_seconds > 0:
                lo = max(0.0, float(min_push_delay_seconds))
                hi = max(lo, float(max_push_delay_seconds))
                _maybe_sleep(random.uniform(lo, hi), dry_run=dry_run)

            default_plats: list[str] = []
            matrix_calls: list[tuple[str, dict[str, Any]]] = []
            for plat, acc in selected_by_plat.items():
                aid = str(acc.get("account_id") or "default").strip().lower() or "default"
                if aid == "default":
                    default_plats.append(plat)
                else:
                    matrix_calls.append((plat, acc))

            all_saved: set[str] = set()
            all_results: list[dict[str, Any]] = []
            if default_plats:
                s_def, r_def = _run_push_bundle_subprocess(
                    bundle_dir=bundle_dir,
                    platforms_list=default_plats,
                    profile_root=profile_root,
                    project_id=project_id,
                    needs_login_platforms=needs_login_platforms,
                    errors=errors,
                    video_mode=video_mode,
                )
                all_saved.update(s_def)
                all_results.extend(r_def)

            for plat, acc in matrix_calls:
                aid = str(acc.get("account_id") or "default").strip().lower() or "default"
                target_cdp = resolve_account_cdp_url(project_id, plat, aid)
                s_mat, r_mat = _run_push_bundle_subprocess(
                    bundle_dir=bundle_dir,
                    platforms_list=[plat],
                    profile_root=profile_root,
                    project_id=project_id,
                    needs_login_platforms=needs_login_platforms,
                    errors=errors,
                    video_mode=video_mode,
                    cdp_url=target_cdp,
                )
                all_saved.update(s_mat)
                all_results.extend(r_mat)

            bundles_pushed_this_run += 1
            _apply_cooldown_from_results(all_results, account_by_platform=selected_by_plat)

            for plat in selected_by_plat:
                account_cursors[plat] = next_cursor_by_plat.get(plat, account_cursors.get(plat, 0))

            for plat in all_saved:
                acc = selected_by_plat.get(plat) or {"account_id": "default", "display_name": "默认主号"}
                aid = str(acc.get("account_id") or "default").strip().lower() or "default"
                disp_name = str(acc.get("display_name") or aid)
                did = draft_id_by_plat.get(plat)
                if did is not None:
                    store.update_draft_status(int(did), "in_draft_box", published_account_id=aid)
                pushed_by_account[(plat, aid)] = int(pushed_by_account.get((plat, aid), 0)) + 1
                today_counts[plat] = int(today_counts.get(plat, 0)) + 1
                account_dispatch_log.append(
                    {
                        "platform": plat,
                        "account_id": aid,
                        "display_name": disp_name,
                        "draft_id": int(did) if did is not None else None,
                        "bundle_dir": str(bundle_dir),
                    }
                )

            _refresh_quota_completion()
            return all_saved, all_results

        # Step 1: Fetch latest benchmark articles for all accounts
        for acc in project.get("benchmark_accounts") or []:
            acc_id = str(acc.get("id") or acc.get("name") or "bench")
            acc_name = str(acc.get("name") or acc_id).strip()
            raw_feed_url = str(acc.get("feed_url") or acc.get("url") or "").strip()
            limit = int(acc.get("daily_history_limit", 10))
            try:
                if dry_run:
                    raw_items = _build_dry_run_items(acc_id, today_str)
                elif raw_feed_url.lower().startswith(("http://", "https://")):
                    raw_items = fetch_account_feed(raw_feed_url)
                else:
                    search_url = build_public_search_rss_url(acc_name)
                    raw_items = fetch_account_feed(search_url) if search_url else []

                if target_published_dates is not None:
                    matched = filter_items_by_published_date(raw_items, target_published_dates)
                    for item in matched:
                        url = str(item.get("url") or "").strip()
                        title = str(item.get("title") or "").strip()
                        ref = url or title
                        if ref:
                            date_filtered_pool.append(
                                {
                                    "title": title or ref,
                                    "url": url if url.lower().startswith(("http://", "https://")) else "",
                                    "source_ref": ref,
                                    "account": acc_name,
                                }
                            )

                res = ingest_benchmark_items(
                    store,
                    project_id,
                    acc,
                    raw_items,
                    today_str=today_str,
                    daily_history_limit=limit,
                )
                fetch_summaries.append(res)
                total_fetched += int(res.get("total_ingested") or 0)
            except Exception as exc:
                errors.append(f"fetch[{acc_id}]: {exc}")

        # Step 2: Pick up to `cap` unrewritten benchmark items (deduped by source_ref & cross-account title similarity)
        all_drafts = store.list_drafts(project_id, limit=500)
        already_rewritten_refs = {
            str(d.get("source_ref") or d.get("title") or "").strip()
            for d in all_drafts
            if str(d.get("draft_dir") or "").strip()
        }
        history_titles: list[str] = []
        history_titles_set: set[str] = set()
        for d in all_drafts:
            if str(d.get("draft_dir") or "").strip() or d.get("status") in ("in_draft_box", "published"):
                t = str(d.get("title") or "").strip()
                if t and t not in history_titles_set:
                    history_titles_set.add(t)
                    history_titles.append(t)

        # Track picked titles in current run as (title, account) so cross-account duplicates are blocked
        # while numbered series from the same account in one batch are not false-positived.
        batch_picked_titles: list[tuple[str, str]] = []
        candidates: list[dict[str, str]] = []
        picked_refs: set[str] = set()
        skipped_similar_titles: list[dict[str, str]] = []
        if target_published_dates is not None:
            for item in date_filtered_pool:
                ref = item["source_ref"]
                if not ref or ref in already_rewritten_refs or ref in picked_refs:
                    continue
                cand_title = str(item.get("title") or ref).strip()
                cand_account = str(item.get("account") or "").strip()
                compare_titles = list(history_titles) + [
                    t for t, acc in batch_picked_titles if not cand_account or acc != cand_account
                ]
                matched_title = find_similar_existing_title(cand_title, compare_titles, threshold=0.58)
                if matched_title:
                    skipped_similar_titles.append({"title": cand_title, "matched_title": matched_title})
                    continue
                picked_refs.add(ref)
                batch_picked_titles.append((cand_title, cand_account))
                candidates.append(item)
                if len(candidates) >= cap:
                    break
        else:
            for d in all_drafts:
                if str(d.get("draft_dir") or "").strip():
                    continue
                if d.get("source_type") not in ("benchmark_today", "benchmark_history"):
                    continue
                ref = str(d.get("source_ref") or d.get("title") or "").strip()
                title = str(d.get("title") or "").strip()
                if not ref or ref in already_rewritten_refs or ref in picked_refs:
                    continue
                cand_title = title or ref
                compare_titles = list(history_titles) + [t for t, _ in batch_picked_titles]
                matched_title = find_similar_existing_title(cand_title, compare_titles, threshold=0.58)
                if matched_title:
                    skipped_similar_titles.append({"title": cand_title, "matched_title": matched_title})
                    continue
                picked_refs.add(ref)
                batch_picked_titles.append((cand_title, project["name"]))
                candidates.append(
                    {
                        "title": cand_title,
                        "url": ref if ref.lower().startswith(("http://", "https://")) else "",
                        "source_ref": ref,
                        "account": "",
                    }
                )
                if len(candidates) >= cap:
                    break

        # Step 2.5 (SG-102): Smart backlog cap brake before Step 3 AI rewrite
        effective_backlog_cap = (
            store.get_pending_backlog_cap(project_id)
            if max_pending_backlog is None
            else max(0, min(100, int(max_pending_backlog)))
        )
        pending_topic_count = store.count_pending_draft_topics(project_id)
        backlog_paused = effective_backlog_cap > 0 and pending_topic_count >= effective_backlog_cap
        if backlog_paused:
            candidates = []
        elif effective_backlog_cap > 0:
            remaining_backlog_slots = effective_backlog_cap - pending_topic_count
            if len(candidates) > remaining_backlog_slots:
                candidates = candidates[:remaining_backlog_slots]

        # Step 3: Download & anti-AI rewrite each candidate into 4 platforms
        resolved_llm_key, _, _ = resolve_llm_credentials()
        api_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        gw_token = (os.environ.get("SG_GATEWAY_TOKEN") or "").strip()
        has_real_key = (
            bool(resolved_llm_key)
            or (bool(api_key) and not api_key.startswith(("REPLACE_", "CHANGE_")))
            or (bool(gw_token) and not gw_token.startswith(("REPLACE_", "CHANGE_")))
        )
        effective_rewrite_dry_run = bool(dry_run) or (not has_real_key)
        effective_no_png = bool(no_png) or bool(dry_run)

        own_project_name = str(project.get("name") or "").strip()
        project_benchmark_names: list[str] = []
        seen_bnames: set[str] = set()
        for acc in project.get("benchmark_accounts") or []:
            if not isinstance(acc, dict):
                continue
            for raw_n in (acc.get("name"), acc.get("id"), acc.get("account_name"), acc.get("account_id")):
                s = str(raw_n or "").strip()
                if len(s) < 2 or (own_project_name and s == own_project_name):
                    continue
                if s.lower() not in seen_bnames:
                    seen_bnames.add(s.lower())
                    project_benchmark_names.append(s)

        proj_drafts_dir = Path(drafts_root) / project_id
        rewritten_items: list[dict[str, Any]] = []
        resumed_items: list[dict[str, Any]] = []
        pushed_draft_count = 0
        resumed_pushed_count = 0
        needs_login_platforms: list[str] = []
        ai_clean_platforms = 0
        ai_total_platforms = 0
        newly_attempted_dirs: set[str] = set()

        for cand in candidates:
            try:
                cand_account = str(cand.get("account") or "").strip()
                if own_project_name and cand_account == own_project_name:
                    cand_account = ""
                rw_res = rewrite_article_to_four_platforms(
                    source_title=cand["title"],
                    source_url=cand["url"],
                    source_account=cand_account,
                    out_dir=proj_drafts_dir,
                    project_name=project["name"],
                    product_brief=project.get("product_brief") or {},
                    dry_run=effective_rewrite_dry_run,
                    no_png=effective_no_png,
                    extra_redact_names=project_benchmark_names,
                )
                bundle_dir = Path(rw_res["bundle_dir"])
                newly_attempted_dirs.add(str(bundle_dir))
                created_records = _register_rewritten_bundle(
                    store,
                    project_id,
                    bundle_dir,
                    source_ref=cand["source_ref"],
                )
                flavor_report = rw_res.get("ai_flavor_report") or {}
                for rep in flavor_report.values():
                    ai_total_platforms += 1
                    if rep.get("is_clean"):
                        ai_clean_platforms += 1

                # SG-74/SG-75: Only pre-build all videos when explicitly requested (default on-demand per push/click)
                if prebuild_all_videos and not dry_run and any(p in ("douyin", "channels") for p in target_platforms):
                    _ensure_short_video_before_push(
                        bundle_dir,
                        target_platforms,
                        errors,
                        video_mode=video_mode,
                    )

                # Step 4: Optional unattended push to draft boxes (--non-interactive, NEVER --keep-open, NEVER publish)
                push_ok = False
                push_results: list[dict[str, Any]] = []
                if (
                    push_draft_box
                    and not dry_run
                    and not daily_quota_completed
                    and (push_budget <= 0 or bundles_pushed_this_run < push_budget)
                ):
                    allowed_now = _filter_by_daily_limit(active_platforms)
                    rec_by_plat: dict[str, int] = {}
                    pushable_plats: list[str] = []
                    for p in allowed_now:
                        rec_match = next(
                            (
                                rec
                                for rec in created_records
                                if rec["platform"] == p and rec.get("status") not in ("in_draft_box", "published")
                            ),
                            None,
                        )
                        if rec_match is not None:
                            pushable_plats.append(p)
                            rec_by_plat[p] = int(rec_match["id"])
                    if pushable_plats:
                        saved_plats, push_results = _dispatch_bundle_with_matrix(
                            bundle_dir,
                            pushable_plats,
                            rec_by_plat,
                        )
                        if saved_plats:
                            push_ok = True
                            pushed_draft_count += len(saved_plats)

                rewritten_items.append(
                    {
                        "title": cand["title"],
                        "source_ref": cand["source_ref"],
                        "bundle_dir": str(bundle_dir),
                        "source_downloaded": bool(rw_res.get("source_downloaded")),
                        "ai_flavor_report": flavor_report,
                        "created_draft_ids": [r["id"] for r in created_records],
                        "pushed_to_draft_box": push_ok,
                        "push_results": push_results,
                    }
                )
            except Exception as exc:
                errors.append(f"rewrite[{cand['title'][:24]}]: {exc}")

        # Step 4b: Resume pushing existing rewritten bundles whose target platforms are not yet in_draft_box
        if push_draft_box and not dry_run and not daily_quota_completed:
            pending_bundles = find_pending_push_bundles(all_drafts, active_platforms)
            for bundle in pending_bundles:
                if daily_quota_completed:
                    break
                if push_budget > 0 and bundles_pushed_this_run >= push_budget:
                    break
                bdir_str = bundle["draft_dir"]
                if bdir_str in newly_attempted_dirs:
                    continue
                allowed_now = _filter_by_daily_limit(bundle["platforms"])
                verified_plats: list[str] = []
                draft_id_by_plat: dict[str, int] = {}
                for plat in allowed_now:
                    did = bundle["draft_ids_by_platform"].get(plat)
                    if not did:
                        continue
                    live_rec = store.get_draft(int(did))
                    if live_rec and live_rec.get("status") in ("in_draft_box", "published"):
                        continue
                    verified_plats.append(plat)
                    draft_id_by_plat[plat] = int(did)
                if not verified_plats:
                    continue
                saved_plats, push_results = _dispatch_bundle_with_matrix(
                    Path(bdir_str),
                    verified_plats,
                    draft_id_by_plat,
                )
                saved_ids: list[str] = []
                for plat in saved_plats:
                    draft_id = bundle["draft_ids_by_platform"].get(plat)
                    if draft_id:
                        resumed_pushed_count += 1
                        pushed_draft_count += 1
                        saved_ids.append(draft_id)
                resumed_items.append(
                    {
                        "bundle_dir": bdir_str,
                        "attempted_platforms": verified_plats,
                        "saved_platforms": sorted(saved_plats),
                        "saved_draft_ids": saved_ids,
                        "push_results": push_results,
                    }
                )

        # Step 4c (SG-81): Autonomous daily original fallback when no user task & no benchmark rewrite today
        autonomous_original_created = False
        autonomous_topic_title = ""
        if (
            enable_autonomous_original
            and not daily_quota_completed
            and not backlog_paused
            and pending_topic_count == 0
            and len(rewritten_items) == 0
            and resumed_pushed_count == 0
            and not find_pending_push_bundles(all_drafts, active_platforms)
            and not store.has_today_user_original_task(project_id, today_str=today_str)
        ):
            strategy_profile = store.get_user_strategy_profile(project_id)
            prefs = strategy_profile.get("preferences") if isinstance(strategy_profile.get("preferences"), dict) else {}
            has_strategy = bool(str(strategy_profile.get("summary_markdown") or "").strip()) or bool(
                prefs.get("core_topics")
            )
            remaining_plats = _filter_by_daily_limit(active_platforms)
            if has_strategy and remaining_plats:
                try:
                    proposal = propose_autonomous_daily_original(
                        strategy_profile,
                        project_brief=project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None,
                        recent_titles=[str(d.get("title") or "") for d in all_drafts[:30]],
                        today_str=today_str,
                        dry_run=dry_run,
                    )
                    auto_hash = hashlib.sha256(
                        f"{project_id}|{today_str}|{proposal['topic_title']}".encode("utf-8")
                    ).hexdigest()[:8]
                    auto_dir = Path(drafts_root) / project_id / today_str / f"auto-original-{auto_hash}"
                    gen_res = generate_original_to_platforms(
                        proposal["topic_title"],
                        proposal["user_input"],
                        output_dir=auto_dir,
                        project_brief=project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None,
                        input_mode="outline",
                        style=proposal.get("style") or "sharp_opinion",
                        platforms=remaining_plats,
                        dry_run=dry_run,
                        render_png=False,
                    )
                    auto_records: list[dict[str, Any]] = []
                    plat_map = gen_res.get("platforms") or {}
                    for plat in remaining_plats:
                        p_info = plat_map.get(plat) or {}
                        rec = store.create_draft_record(
                            project_id,
                            source_type="original",
                            source_ref=f"auto-original:{today_str}:{auto_hash}",
                            platform=plat,
                            title=str(p_info.get("title") or proposal["topic_title"]),
                            status="draft_generated",
                            draft_dir=str(auto_dir),
                        )
                        auto_records.append(rec)
                    autonomous_original_created = True
                    autonomous_topic_title = str(proposal["topic_title"])

                    if push_draft_box and not dry_run and (push_budget <= 0 or bundles_pushed_this_run < push_budget):
                        auto_id_by_plat = {rec["platform"]: int(rec["id"]) for rec in auto_records}
                        saved_plats, _ = _dispatch_bundle_with_matrix(
                            auto_dir,
                            remaining_plats,
                            auto_id_by_plat,
                        )
                        pushed_draft_count += len(saved_plats)
                except Exception as exc:
                    errors.append(f"autonomous_original: {exc}")

        pending_topic_count = store.count_pending_draft_topics(project_id)

    if cooldowns_dirty:
        save_platform_cooldowns(resolved_cooldown_path, cooldowns)

    audit_summary: dict[str, Any] | None = None
    if push_draft_box and not dry_run and (pushed_draft_count > 0 or errors):
        try:
            import verify_draft_boxes  # noqa: E402

            # Under offline unittest (unless run_draft_box_audit is mocked), use dry_run=True to avoid touching live browser
            audit_dry = "unittest" in sys.modules and getattr(
                verify_draft_boxes.run_draft_box_audit, "__module__", ""
            ) == "verify_draft_boxes"
            audit_summary = verify_draft_boxes.run_draft_box_audit(
                project_id=project_id,
                db_path=db_path,
                drafts_root=drafts_root,
                dry_run=audit_dry,
            )
        except Exception as exc:
            errors.append(f"audit: {exc}")

    # Step 5: Save daily run report JSON
    daily_runs_dir = Path(drafts_root) / project_id / "daily_runs"
    daily_runs_dir.mkdir(parents=True, exist_ok=True)
    report_path = daily_runs_dir / f"{today_str}.json"
    idle_noop = (
        not autonomous_original_created
        and (
            (
                len(rewritten_items) == 0
                and pushed_draft_count == 0
                and not needs_login_platforms
                and not errors
            )
            or (
                daily_quota_completed
                and pushed_draft_count == 0
                and not needs_login_platforms
                and not errors
            )
        )
    )
    summary: dict[str, Any] = {
        "ok": True,
        "skipped": False,
        "draft_only": DRAFT_ONLY,
        "project_id": project_id,
        "date": today_str,
        "published_date_filter": published_date_filter,
        "target_published_date": target_published_date,
        "target_published_dates": sorted(target_published_dates) if target_published_dates is not None else None,
        "platforms": target_platforms,
        "cooldown_skipped_platforms": cooldown_skipped_platforms,
        "daily_limits": daily_limits,
        "today_pushed_counts": today_counts,
        "daily_limit_reached_platforms": sorted(daily_limit_reached_set),
        "daily_quota_completed": daily_quota_completed,
        "pending_topic_count": pending_topic_count,
        "pending_backlog_cap": effective_backlog_cap,
        "backlog_paused": backlog_paused,
        "autonomous_original_created": autonomous_original_created,
        "autonomous_topic_title": autonomous_topic_title,
        "max_pushes_per_run": int(max_pushes_per_run),
        "bundles_pushed_this_run": bundles_pushed_this_run,
        "video_mode": video_mode,
        "dry_run": dry_run,
        "fetched_count": total_fetched,
        "rewritten_count": len(rewritten_items),
        "created_drafts_count": sum(len(x["created_draft_ids"]) for x in rewritten_items),
        "pushed_draft_count": pushed_draft_count,
        "resumed_pushed_count": resumed_pushed_count,
        "skipped_similar_count": len(skipped_similar_titles),
        "skipped_similar_titles": skipped_similar_titles,
        "needs_login_platforms": needs_login_platforms,
        "ai_clean_platforms": ai_clean_platforms,
        "ai_total_platforms": ai_total_platforms,
        "rewritten": rewritten_items,
        "resumed": resumed_items,
        "account_dispatches": account_dispatch_log,
        "audit_summary": audit_summary,
        "errors": errors,
        "report_path": str(report_path),
        "idle_noop": idle_noop,
        "wecom_sent": False,
    }

    # Step 6: Optional WeCom Markdown daily report (silent no-op when nothing changed)
    if notify_wecom and not dry_run and not idle_noop:
        wecom_md = build_wecom_daily_markdown(summary)
        summary["wecom_sent"] = send_wecom_notification(wecom_md)

    report_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Daily unattended benchmark fetch, anti-AI 4-platform rewrite, and draft-box push (DRAFT_ONLY)."
    )
    parser.add_argument("--project", default="petenna", help="Target project_id (default: petenna)")
    parser.add_argument("--db", default="data/social_growth.db", help="SQLite DB path")
    parser.add_argument("--config-flag", default="config/enabled", help="Soft switch file path")
    parser.add_argument("--drafts-root", default="drafts", help="Drafts output root directory")
    parser.add_argument("--profile-root", default="data/browser_profiles", help="Browser profiles root")
    parser.add_argument(
        "--max-articles",
        type=int,
        default=3,
        help="Max articles to rewrite per day (0 = unlimited up to 50 safety cap; default: 3)",
    )
    parser.add_argument(
        "--published-date-filter",
        default="all",
        help="Filter articles by published_date: recent2d | yesterday | today | all | YYYY-MM-DD (default: all)",
    )
    parser.add_argument(
        "--platforms",
        default="xiaohongshu,douyin,wechat,channels",
        help="Comma-separated platforms for draft-box push",
    )
    parser.add_argument(
        "--video-mode",
        default="story_broll",
        help="Short-video synthesis mode for douyin/channels (default: story_broll)",
    )
    parser.add_argument(
        "--jitter-min-seconds",
        type=int,
        default=240,
        help="Minimum random startup jitter in seconds to break fixed clock patterns (default: 240)",
    )
    parser.add_argument(
        "--jitter-max-seconds",
        type=int,
        default=720,
        help="Maximum random startup jitter in seconds to break fixed clock patterns (default: 720)",
    )
    parser.add_argument(
        "--max-pushes-per-run",
        type=int,
        default=3,
        help="Maximum draft bundles pushed per run (0 = unlimited; default: 3)",
    )
    parser.add_argument(
        "--min-push-delay",
        type=int,
        default=45,
        help="Minimum random delay in seconds between consecutive bundle pushes (default: 45)",
    )
    parser.add_argument(
        "--max-push-delay",
        type=int,
        default=120,
        help="Maximum random delay in seconds between consecutive bundle pushes (default: 120)",
    )
    parser.add_argument(
        "--cooldown-hours",
        type=float,
        default=4.0,
        help="Cooldown circuit-breaker window in hours after login_required or repeated failures (default: 4.0)",
    )
    parser.add_argument(
        "--max-pending-backlog",
        type=int,
        default=None,
        help="Optional override for pending draft topic backlog cap (0 = unlimited, 1..100; default: project setting)",
    )
    parser.add_argument(
        "--active-window-start",
        default=None,
        help="Optional HH:MM active window start; runs outside [start, end] skip cleanly (night silence)",
    )
    parser.add_argument(
        "--active-window-end",
        default=None,
        help="Optional HH:MM active window end; runs outside [start, end] skip cleanly (night silence)",
    )
    parser.add_argument(
        "--skip-window-check",
        action="store_true",
        help="Skip active-window check (for manual immediate runs)",
    )
    parser.add_argument(
        "--push-draft-box",
        action="store_true",
        help="Push generated drafts to platform draft boxes (without --keep-open; never publishes)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Offline dry-run (no network, no browser, no WeCom)")
    parser.add_argument("--no-png", action="store_true", help="Skip headless PNG card/cover rendering")
    parser.add_argument("--notify-wecom", action="store_true", help="Send WeCom Markdown daily report")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    res = run_daily_automation(
        project_id=args.project,
        db_path=args.db,
        config_flag=args.config_flag,
        drafts_root=args.drafts_root,
        profile_root=args.profile_root,
        max_articles=args.max_articles,
        platforms=args.platforms,
        published_date_filter=args.published_date_filter,
        video_mode=args.video_mode,
        push_draft_box=args.push_draft_box,
        dry_run=args.dry_run,
        no_png=args.no_png,
        notify_wecom=args.notify_wecom,
        jitter_min_seconds=args.jitter_min_seconds,
        jitter_max_seconds=args.jitter_max_seconds,
        max_pushes_per_run=args.max_pushes_per_run,
        min_push_delay_seconds=args.min_push_delay,
        max_push_delay_seconds=args.max_push_delay,
        cooldown_hours=args.cooldown_hours,
        max_pending_backlog=args.max_pending_backlog,
        active_window_start=args.active_window_start,
        active_window_end=args.active_window_end,
        skip_window_check=args.skip_window_check,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", False) else 1


if __name__ == "__main__":
    raise SystemExit(main())
