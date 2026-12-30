#!/usr/bin/env python3
"""Independent 4-platform draft-box verification & audit task (DRAFT_ONLY = True, read-only).

Pure Python 3 stdlib + optional lazy Playwright CDP (strictly loopback 127.0.0.1 / localhost).
NEVER modifies drafts and NEVER clicks publish.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from generate_daily_drafts import send_wecom_notification  # noqa: E402
from project_store import ProjectStore  # noqa: E402
from unified_browser import (  # noqa: E402
    DEFAULT_CDP_URL,
    match_platform_page,
    resolve_project_cdp_url,
)


DRAFT_ONLY = True
AUDIT_PLATFORMS = ("wechat", "xiaohongshu", "douyin", "channels")

PLATFORM_LABELS = {
    "wechat": "微信公众号",
    "xiaohongshu": "小红书",
    "douyin": "抖音",
    "channels": "微信视频号",
}

DRAFT_BOX_LIST_URLS = {
    "xiaohongshu": "https://creator.xiaohongshu.com/new/note-manager?tab=draft",
    "douyin": "https://creator.douyin.com/creator-micro/content/upload",
    "channels": "https://channels.weixin.qq.com/platform/post/list",
    "wechat": "https://mp.weixin.qq.com/",
}


def _norm_title(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(text or "")).lower()


def _titles_match(expected: str, observed: str) -> bool:
    ne = _norm_title(expected)
    no = _norm_title(observed)
    if not ne or not no:
        return False
    if ne in no or no in ne:
        return True
    if len(ne) >= 6 and ne[:6] in no:
        return True
    return difflib.SequenceMatcher(None, ne, no).ratio() >= 0.62


def evaluate_platform_audit(
    platform: str,
    expected_titles: list[str],
    observed_items: list[dict[str, Any]],
    *,
    require_cover: bool = False,
) -> dict[str, Any]:
    """Compare expected in_draft_box titles against observed draft-box items (pure stdlib)."""
    clean_expected = [str(t or "").strip() for t in (expected_titles or []) if str(t or "").strip()]
    obs_list = [it for it in (observed_items or []) if isinstance(it, dict) and str(it.get("title") or "").strip()]

    # Douyin web supports only a single pending video slot ("继续编辑" banner)
    if platform == "douyin" and clean_expected and any(bool(it.get("slot_occupied")) for it in obs_list):
        return {
            "platform": platform,
            "label": PLATFORM_LABELS.get(platform, platform),
            "status": "pass",
            "expected_count": len(clean_expected),
            "matched_count": 1,
            "observed_count": len(obs_list),
            "missing_titles": [],
            "missing_cover_titles": [],
            "single_slot_mode": True,
        }

    matched_count = 0
    missing_titles: list[str] = []
    missing_cover_titles: list[str] = []

    for exp in clean_expected:
        matched_item = None
        for obs in obs_list:
            if _titles_match(exp, str(obs.get("title") or "")):
                matched_item = obs
                break
        if matched_item is None:
            missing_titles.append(exp)
        else:
            matched_count += 1
            if require_cover and not bool(matched_item.get("has_cover", False)):
                missing_cover_titles.append(exp)

    if not clean_expected:
        status = "pass"
    elif missing_titles:
        status = "fail"
    elif missing_cover_titles:
        status = "warn"
    else:
        status = "pass"

    return {
        "platform": platform,
        "label": PLATFORM_LABELS.get(platform, platform),
        "status": status,
        "expected_count": len(clean_expected),
        "matched_count": matched_count,
        "observed_count": len(obs_list),
        "missing_titles": missing_titles,
        "missing_cover_titles": missing_cover_titles,
    }


def build_audit_wecom_markdown(audit_report: dict[str, Any]) -> str:
    """Format 4-platform draft-box verification report into a concise WeCom Markdown checklist."""
    project_id = str(audit_report.get("project_id") or "petenna")
    mode = "离线文件体检" if audit_report.get("dry_run") else "常驻浏览器草稿箱实检"
    checked_at = str(audit_report.get("checked_at") or "")
    lines = [
        f"### 🔍 四平台草稿箱验收体检单（{mode}）",
        f"> **项目**：`{project_id}` | **时间**：{checked_at[:19].replace('T', ' ')}",
    ]
    platforms = audit_report.get("platforms") or {}
    for plat in AUDIT_PLATFORMS:
        info = platforms.get(plat) or {}
        label = str(info.get("label") or PLATFORM_LABELS.get(plat, plat))
        st = str(info.get("status") or "pass")
        exp_n = int(info.get("expected_count") or 0)
        mat_n = int(info.get("matched_count") or 0)
        miss = list(info.get("missing_titles") or [])
        miss_cov = list(info.get("missing_cover_titles") or [])
        if info.get("single_slot_mode"):
            lines.append(
                f"- **{label}**：✅ 单槽暂存已就绪（请先在抖音「继续编辑」发布当前条）"
            )
            continue
        if st == "pass":
            badge = "✅ 正常"
        elif st == "warn":
            badge = "⚠️ 缺封面"
        else:
            badge = "❌ 未入箱"
        line = f"- **{label}**：{badge}（核验 {mat_n}/{exp_n}）"
        if miss_cov:
            line += f" | 缺封面：{', '.join(t[:18] for t in miss_cov[:3])}"
        if miss:
            line += f" | 未入箱：{', '.join(t[:18] for t in miss[:3])}"
        lines.append(line)
    return "\n".join(lines)


def _validate_loopback_cdp_url(cdp_url: str) -> str:
    base = (cdp_url or DEFAULT_CDP_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"CDP URL must be loopback-only (127.0.0.1/localhost): {cdp_url!r}")
    return base


def _inspect_local_bundle_assets(draft_rec: dict[str, Any]) -> dict[str, Any]:
    plat = str(draft_rec.get("platform") or "").strip().lower()
    title = str(draft_rec.get("title") or "").strip()
    ddir_str = str(draft_rec.get("draft_dir") or "").strip()
    ddir = Path(ddir_str) if ddir_str else None
    exists = False
    has_cover = True
    if ddir and ddir.is_dir():
        if plat == "wechat":
            exists = (ddir / "wechat" / "article.html").is_file() or (ddir / "wechat" / "meta.json").is_file()
            cov = ddir / "wechat" / "cover.png"
            has_cover = cov.is_file() and cov.stat().st_size > 0
        elif plat == "xiaohongshu":
            exists = (ddir / "xiaohongshu" / "post.json").is_file()
            c1 = ddir / "xiaohongshu" / "cards" / "card_01.png"
            has_cover = c1.is_file() and c1.stat().st_size > 0
        elif plat == "douyin":
            mp4 = ddir / "video" / "short_video.mp4"
            exists = (ddir / "douyin" / "post.json").is_file() and mp4.is_file() and mp4.stat().st_size > 0
        elif plat == "channels":
            ch_mp4 = ddir / "video" / "short_video_channels.mp4"
            base_mp4 = ddir / "video" / "short_video.mp4"
            has_mp4 = (ch_mp4.is_file() and ch_mp4.stat().st_size > 0) or (
                base_mp4.is_file() and base_mp4.stat().st_size > 0
            )
            exists = (ddir / "channels" / "post.json").is_file() and has_mp4
    return {"title": title, "exists": exists, "has_cover": has_cover}


def _scrape_live_draft_box_items(cdp_url: str) -> dict[str, list[dict[str, Any]]]:
    """Read-only CDP scrape of recent draft items from 4 platform draft-box list pages."""
    observed: dict[str, list[dict[str, Any]]] = {p: [] for p in AUDIT_PLATFORMS}
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return observed

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        for plat in AUDIT_PLATFORMS:
            try:
                page = match_platform_page(list(context.pages), plat)
                if page is None:
                    continue
                if plat == "wechat":
                    m = re.search(r"[?&]token=(\d+)", str(getattr(page, "url", "") or ""))
                    if m:
                        token = m.group(1)
                        list_url = (
                            f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77"
                            f"&action=list_card&token={token}&lang=zh_CN"
                        )
                        page.goto(list_url, wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(1500)
                        items = page.evaluate(
                            """() => {
                                const cards = Array.from(document.querySelectorAll('.weui-desktop-card, .appmsg, .weui-desktop-appmsg__card'));
                                return cards.slice(0, 15).map(c => {
                                    const tEl = c.querySelector('.weui-desktop-appmsg__title, .appmsg_title, a[title], h4');
                                    const title = ((tEl && (tEl.getAttribute('title') || tEl.innerText)) || c.innerText || '').trim().split('\\n')[0];
                                    const img = c.querySelector('img[src], [style*="background-image"]');
                                    let hasCover = false;
                                    if (img) {
                                        const src = (img.getAttribute('src') || '').trim();
                                        const bg = (window.getComputedStyle(img).backgroundImage || '').trim();
                                        hasCover = Boolean((src && !src.includes('placeholder')) || (bg && bg.includes('url(')));
                                    }
                                    return { title, has_cover: hasCover };
                                }).filter(x => x.title);
                            }"""
                        )
                        if isinstance(items, list):
                            observed[plat] = items
                elif plat == "douyin":
                    page.goto(DRAFT_BOX_LIST_URLS["douyin"], wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1800)
                    has_slot = bool(
                        page.evaluate(
                            """() => {
                                const txt = (document.body && (document.body.innerText || document.body.textContent)) || '';
                                return txt.includes('你还有上次未发布的视频') || (txt.includes('继续编辑') && txt.includes('放弃'));
                            }"""
                        )
                    )
                    if has_slot:
                        observed["douyin"] = [
                            {
                                "title": "抖音单槽待发布草稿（继续编辑）",
                                "has_cover": True,
                                "slot_occupied": True,
                            }
                        ]
                else:
                    page.goto(DRAFT_BOX_LIST_URLS[plat], wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1800)
                    items = page.evaluate(
                        """() => {
                            const txt = (document.body && (document.body.innerText || document.body.textContent)) || '';
                            return txt.split(/\\r?\\n/).map(s => s.trim()).filter(s => s.length >= 4 && s.length <= 80).slice(0, 60)
                                .map(title => ({ title, has_cover: true }));
                        }"""
                    )
                    if isinstance(items, list):
                        observed[plat] = items
            except Exception:
                continue
    return observed


def run_draft_box_audit(
    *,
    project_id: str = "petenna",
    db_path: Path | str = Path("data/social_growth.db"),
    drafts_root: Path | str = Path("drafts"),
    cdp_url: str | None = None,
    dry_run: bool = False,
    lookback_hours: int = 24,
    notify_wecom: bool = False,
) -> dict[str, Any]:
    """Audit recent in_draft_box records against local bundle files (dry_run) or live CDP draft boxes."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    resolved_cdp_url = cdp_url or resolve_project_cdp_url(project_id)
    if not dry_run:
        resolved_cdp_url = _validate_loopback_cdp_url(resolved_cdp_url)

    now_utc = dt.datetime.now(dt.timezone.utc)
    cutoff = now_utc - dt.timedelta(hours=max(1, int(lookback_hours)))
    today_str = dt.date.today().isoformat()

    expected_by_plat: dict[str, list[dict[str, Any]]] = {p: [] for p in AUDIT_PLATFORMS}
    with ProjectStore(db_path) as store:
        drafts = store.list_drafts(project_id, limit=200)
        for d in drafts:
            if d.get("status") != "in_draft_box":
                continue
            plat = str(d.get("platform") or "").strip().lower()
            if plat not in expected_by_plat:
                continue
            updated_raw = str(d.get("updated_at") or d.get("created_at") or "").strip()
            include = True
            if updated_raw:
                try:
                    ts = dt.datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=dt.timezone.utc)
                    include = ts >= cutoff
                except ValueError:
                    include = True
            if include:
                expected_by_plat[plat].append(d)

    observed_by_plat: dict[str, list[dict[str, Any]]] = {p: [] for p in AUDIT_PLATFORMS}
    if dry_run:
        for plat, recs in expected_by_plat.items():
            for rec in recs:
                chk = _inspect_local_bundle_assets(rec)
                if chk["exists"]:
                    observed_by_plat[plat].append({"title": chk["title"], "has_cover": chk["has_cover"]})
    else:
        observed_by_plat = _scrape_live_draft_box_items(resolved_cdp_url)

    platform_results: dict[str, dict[str, Any]] = {}
    for plat in AUDIT_PLATFORMS:
        exp_titles = [str(r.get("title") or "").strip() for r in expected_by_plat[plat] if str(r.get("title") or "").strip()]
        platform_results[plat] = evaluate_platform_audit(
            plat,
            exp_titles,
            observed_by_plat.get(plat) or [],
            require_cover=(plat == "wechat"),
        )

    statuses = [v["status"] for v in platform_results.values()]
    if "fail" in statuses:
        overall_status = "fail"
    elif "warn" in statuses:
        overall_status = "warn"
    else:
        overall_status = "pass"

    runs_dir = Path(drafts_root) / project_id / "daily_runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    report_path = runs_dir / f"audit_{today_str}.json"

    report: dict[str, Any] = {
        "ok": True,
        "draft_only": DRAFT_ONLY,
        "project_id": project_id,
        "cdp_url": resolved_cdp_url,
        "dry_run": dry_run,
        "lookback_hours": int(lookback_hours),
        "overall_status": overall_status,
        "checked_at": now_utc.isoformat(),
        "platforms": platform_results,
        "report_path": str(report_path),
        "wecom_sent": False,
    }
    report["markdown"] = build_audit_wecom_markdown(report)
    if notify_wecom and not dry_run:
        report["wecom_sent"] = send_wecom_notification(report["markdown"])

    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only 4-platform draft-box verification & audit task (DRAFT_ONLY = True)."
    )
    parser.add_argument("--project", default="petenna", help="Target project_id (default: petenna)")
    parser.add_argument("--db", default="data/social_growth.db", help="SQLite DB path")
    parser.add_argument("--drafts-root", default="drafts", help="Drafts root directory")
    parser.add_argument(
        "--cdp-url",
        default=None,
        help=f"Loopback CDP URL (default: per-project isolated port; {DEFAULT_CDP_URL} for petenna)",
    )
    parser.add_argument("--lookback-hours", type=int, default=24, help="Lookback window in hours (default: 24)")
    parser.add_argument("--dry-run", action="store_true", help="Offline local bundle & DB integrity check (no browser)")
    parser.add_argument("--notify-wecom", action="store_true", help="Send audit Markdown report to WeCom webhook")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = run_draft_box_audit(
        project_id=args.project,
        db_path=args.db,
        drafts_root=args.drafts_root,
        cdp_url=args.cdp_url,
        dry_run=args.dry_run,
        lookback_hours=args.lookback_hours,
        notify_wecom=args.notify_wecom,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
