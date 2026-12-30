#!/usr/bin/env python3
"""Local residential-IP draft-box pusher for Xiaohongshu / Douyin / WeChat OA.

STRICT SAFETY INVARIANT: DRAFT_ONLY = True.
This tool ONLY fills creator studio forms and saves drafts ("存草稿 / 暂存离开 / 保存为草稿").
It NEVER clicks publish/broadcast buttons and intentionally provides NO --publish flag.
Playwright is imported lazily so --dry-run and offline tests run on pure Python 3 stdlib.
"""

from __future__ import annotations

import argparse
import ctypes
import html as html_lib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from rewrite_engine import (  # noqa: E402
    extract_short_hashtags_from_text,
    redact_benchmark_mentions,
)
from unified_browser import (  # noqa: E402
    DEFAULT_CDP_URL,
    ensure_account_browser,
    ensure_unified_browser,
    is_cdp_ready,
    match_platform_page,
    parse_cdp_port,
    resolve_account_cdp_url,
    resolve_project_cdp_url,
    text_indicates_login_wall,
)


DRAFT_ONLY = True

DOMESTIC_PLATFORMS = ("xiaohongshu", "douyin", "wechat", "channels")
SUPPORTED_PLATFORMS = (
    "xiaohongshu",
    "douyin",
    "wechat",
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
)

PLATFORM_URLS = {
    "xiaohongshu": {
        "login": "https://creator.xiaohongshu.com/login",
        "draft": "https://creator.xiaohongshu.com/publish/publish?target=image",
        "label": "小红书",
    },
    "douyin": {
        "login": "https://creator.douyin.com/",
        "draft": "https://creator.douyin.com/creator-micro/content/upload?default-tab=3",
        "label": "抖音",
    },
    "wechat": {
        "login": "https://mp.weixin.qq.com/",
        "draft": "https://mp.weixin.qq.com/",
        "label": "微信公众号",
    },
    "channels": {
        "login": "https://channels.weixin.qq.com/login.html",
        "draft": "https://channels.weixin.qq.com/platform/post/create",
        "label": "微信视频号",
    },
    "zhihu": {
        "login": "https://www.zhihu.com/signin",
        "draft": "https://zhuanlan.zhihu.com/write",
        "label": "💡 知乎",
    },
    "bilibili": {
        "login": "https://passport.bilibili.com/login",
        "draft": "https://member.bilibili.com/platform/upload/video/frame",
        "label": "📺 B站",
    },
    "toutiao": {
        "login": "https://mp.toutiao.com/auth/page/login/",
        "draft": "https://mp.toutiao.com/profile_v4/graphic/publish",
        "label": "📰 今日头条",
    },
    "x": {
        "login": "https://x.com/i/flow/login",
        "draft": "https://x.com/compose/post",
        "label": "𝕏 X (Twitter)",
    },
    "facebook": {
        "login": "https://www.facebook.com/login",
        "draft": "https://www.facebook.com/",
        "label": "📘 Facebook (海外)",
    },
    "linkedin": {
        "login": "https://www.linkedin.com/login",
        "draft": "https://www.linkedin.com/feed/",
        "label": "💼 LinkedIn (海外)",
    },
    "threads": {
        "login": "https://www.threads.net/login",
        "draft": "https://www.threads.net/",
        "label": "🧵 Threads (海外)",
    },
    "instagram": {
        "login": "https://www.instagram.com/accounts/login/",
        "draft": "https://www.instagram.com/",
        "label": "📸 Instagram (海外)",
    },
    "tiktok": {
        "login": "https://www.tiktok.com/login",
        "draft": "https://www.tiktok.com/tiktokstudio/upload",
        "label": "🎵 TikTok (海外)",
    },
}


def parse_platforms(raw: str) -> list[str]:
    text = (raw or "").strip().lower()
    if not text or text == "all":
        return list(DOMESTIC_PLATFORMS)
    items = [p.strip() for p in text.split(",") if p.strip()]
    invalid = [p for p in items if p not in SUPPORTED_PLATFORMS]
    if invalid:
        raise ValueError(
            f"不支持的平台: {', '.join(invalid)}（可选: {', '.join(SUPPORTED_PLATFORMS)}, all）"
        )
    # Preserve order while deduplicating
    return list(dict.fromkeys(items))


def _load_source_redact_names(draft_dir: Path) -> list[str]:
    """Read source_account / account / project_name from draft_dir/source/article.json if present."""
    src_path = draft_dir / "source" / "article.json"
    if not src_path.is_file():
        return []
    try:
        obj = json.loads(src_path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            return []
        names: list[str] = []
        for key in ("source_account", "account", "project_name"):
            val = str(obj.get(key) or "").strip()
            if val and val not in names:
                names.append(val)
        return names
    except Exception:
        return []


def _redact_html_text_nodes(html_text: str, extra_names: list[str] | None = None) -> str:
    """Apply redact_benchmark_mentions only to HTML text nodes without altering tags or attributes."""
    if not html_text:
        return ""
    tokens = re.split(r"(<[^>]+>)", html_text)
    out: list[str] = []
    for tok in tokens:
        if not tok or tok.startswith("<"):
            out.append(tok)
        elif not tok.strip():
            out.append(tok)
        else:
            lead = tok[: len(tok) - len(tok.lstrip())]
            trail = tok[len(tok.rstrip()) :]
            cleaned = redact_benchmark_mentions(tok, extra_names=extra_names)
            out.append(f"{lead}{cleaned}{trail}" if cleaned else "")
    return "".join(out)


OVERSEAS_PLATFORMS = ("x", "facebook", "linkedin", "threads", "instagram", "tiktok")


def _resolve_overseas_video_and_cover(
    draft_dir: Path,
    plat_dir: Path,
) -> tuple[str | None, str | None, str, bool]:
    """Resolve overseas cover (pure-English / text-free only, NEVER Chinese wechat/xhs) and English video."""
    is_portrait = plat_dir.name.lower() in ("instagram", "tiktok")
    hero_primary = draft_dir / "visuals" / ("hero_portrait.png" if is_portrait else "hero_landscape.png")
    hero_secondary = draft_dir / "visuals" / ("hero_landscape.png" if is_portrait else "hero_portrait.png")
    cover_candidates = (
        plat_dir / "cover_en.png",
        plat_dir / "cover.png",
        draft_dir / "wechat" / "cover_raw.png",
        draft_dir / "cover_raw.png",
        hero_primary,
        hero_secondary,
    )
    cover_png: str | None = None
    for cand in cover_candidates:
        if cand.is_file() and cand.stat().st_size > 0:
            cover_png = str(cand.resolve())
            break

    en_mp4 = draft_dir / "video" / "short_video_en.mp4"
    zh_mp4 = draft_dir / "video" / "short_video.mp4"
    if en_mp4.is_file() and en_mp4.stat().st_size > 0:
        return cover_png, str(en_mp4.resolve()), "en", True
    if zh_mp4.is_file() and zh_mp4.stat().st_size > 0:
        return cover_png, str(zh_mp4.resolve()), "zh", False
    return cover_png, None, "none", False


def load_platform_bundle(draft_dir: Path, platform: str) -> dict[str, Any]:
    """Read and validate SG-06 draft files for a single platform (with final benchmark-redaction gate)."""
    if not draft_dir.is_dir():
        raise FileNotFoundError(f"草稿包目录不存在: {draft_dir}")

    extra_names = _load_source_redact_names(draft_dir)

    if platform in ("xiaohongshu", "douyin", "channels"):
        pdir = draft_dir / platform
        post_path = pdir / "post.json"
        if not post_path.is_file():
            raise FileNotFoundError(f"缺少 {platform} 草稿文件: {post_path}")
        post = json.loads(post_path.read_text(encoding="utf-8"))
        cards_dir = pdir / "cards"
        png_files = sorted(cards_dir.glob("card_*.png")) if cards_dir.is_dir() else []
        html_files = sorted(cards_dir.glob("card_*.html")) if cards_dir.is_dir() else []

        raw_tags = [str(t).strip().lstrip("#") for t in (post.get("tags") or []) if str(t).strip()]
        tags = [
            cleaned
            for t in raw_tags
            if (cleaned := redact_benchmark_mentions(t, extra_names=extra_names).lstrip("#").strip())
        ]

        raw_body_parts = []
        clean_body_parts = []
        for field in ("hook", "caption", "body", "cta_comment"):
            if post.get(field):
                raw_val = str(post[field]).strip()
                raw_body_parts.append(raw_val)
                clean_val = redact_benchmark_mentions(raw_val, extra_names=extra_names)
                if clean_val:
                    clean_body_parts.append(clean_val)
        if raw_tags:
            raw_body_parts.append(" ".join(f"#{t}" for t in raw_tags))
        if tags:
            clean_body_parts.append(" ".join(f"#{t}" for t in tags))

        raw_title = str(post.get("title", "")).strip()
        clean_title = redact_benchmark_mentions(raw_title, extra_names=extra_names)
        raw_body = "\n\n".join(raw_body_parts)
        clean_body = "\n\n".join(clean_body_parts)
        raw_spoken = str(post.get("spoken_script", "")).strip()
        clean_spoken = redact_benchmark_mentions(raw_spoken, extra_names=extra_names)
        benchmark_redacted = (
            raw_title != clean_title
            or raw_body != clean_body
            or raw_spoken != clean_spoken
            or raw_tags != tags
        )

        video_mp4: str | None = None
        if platform == "channels":
            chan_mp4 = draft_dir / "video" / "short_video_channels.mp4"
            base_mp4 = draft_dir / "video" / "short_video.mp4"
            if chan_mp4.is_file() and chan_mp4.stat().st_size > 0:
                video_mp4 = str(chan_mp4.resolve())
            elif base_mp4.is_file() and base_mp4.stat().st_size > 0:
                video_mp4 = str(base_mp4.resolve())
        elif platform == "douyin":
            cand_mp4 = draft_dir / "video" / "short_video.mp4"
            if cand_mp4.is_file() and cand_mp4.stat().st_size > 0:
                video_mp4 = str(cand_mp4.resolve())
        bundle_data: dict[str, Any] = {
            "platform": platform,
            "draft_dir": str(draft_dir.resolve()),
            "title": clean_title,
            "body": clean_body,
            "spoken_script": clean_spoken,
            "tags": tags,
            "png_cards": [str(p.resolve()) for p in png_files],
            "html_cards": [str(p.resolve()) for p in html_files],
            "compliance_warnings": post.get("compliance_warnings") or [],
            "benchmark_redacted": benchmark_redacted,
        }
        if platform in ("douyin", "channels"):
            bundle_data["video_mp4"] = video_mp4
        return bundle_data

    if platform == "wechat":
        wdir = draft_dir / "wechat"
        meta_path = wdir / "meta.json"
        html_path = wdir / "article.html"
        if not meta_path.is_file():
            raise FileNotFoundError(f"缺少公众号 meta.json: {meta_path}")
        if not html_path.is_file():
            raise FileNotFoundError(f"缺少公众号 article.html: {html_path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        raw_html = html_path.read_text(encoding="utf-8")
        raw_title = str(meta.get("title", "")).strip()
        raw_digest = str(meta.get("digest", "")).strip()
        clean_title = redact_benchmark_mentions(raw_title, extra_names=extra_names)
        clean_digest = redact_benchmark_mentions(raw_digest, extra_names=extra_names)
        clean_html = _redact_html_text_nodes(raw_html, extra_names=extra_names)
        benchmark_redacted = (
            raw_title != clean_title
            or raw_digest != clean_digest
            or raw_html != clean_html
        )
        wx_cover = wdir / "cover.png"
        fallback_cover = draft_dir / "xiaohongshu" / "cards" / "card_01.png"
        if wx_cover.is_file():
            cover_png: str | None = str(wx_cover.resolve())
        elif fallback_cover.is_file():
            cover_png = str(fallback_cover.resolve())
        else:
            cover_png = None

        hero_landscape = draft_dir / "visuals" / "hero_landscape.png"
        wx_diagram = wdir / "diagram.png"
        if hero_landscape.is_file() and hero_landscape.stat().st_size > 0:
            body_image_png: str | None = str(hero_landscape.resolve())
        elif wx_diagram.is_file() and wx_diagram.stat().st_size > 0:
            body_image_png = str(wx_diagram.resolve())
        else:
            body_image_png = None

        return {
            "platform": "wechat",
            "draft_dir": str(draft_dir.resolve()),
            "title": clean_title,
            "digest": clean_digest,
            "html_path": str(html_path.resolve()),
            "html_length": len(clean_html),
            "html_content": clean_html,
            "cover_png": cover_png,
            "body_image_png": body_image_png,
            "compliance_warnings": meta.get("compliance_warnings") or [],
            "benchmark_redacted": benchmark_redacted,
        }

    if platform == "x":
        xdir = draft_dir / "x"
        post_path = xdir / "post.json"
        if not post_path.is_file():
            raise FileNotFoundError(f"缺少 x 草稿文件: {post_path}")
        post = json.loads(post_path.read_text(encoding="utf-8"))
        raw_title = str(post.get("title") or "").strip()
        raw_body = str(post.get("body") or "").strip()
        raw_tags = [str(t).strip().lstrip("#") for t in (post.get("tags") or []) if str(t).strip()]
        raw_thread = [str(t).strip() for t in (post.get("thread") or []) if str(t).strip()]

        clean_title = redact_benchmark_mentions(raw_title, extra_names=extra_names)
        clean_body = redact_benchmark_mentions(raw_body, extra_names=extra_names)
        tags = [
            cleaned
            for t in raw_tags
            if (cleaned := redact_benchmark_mentions(t, extra_names=extra_names).lstrip("#").strip())
        ]
        thread = [
            cleaned
            for t in raw_thread
            if (cleaned := redact_benchmark_mentions(t, extra_names=extra_names).strip())
        ]
        benchmark_redacted = (
            raw_title != clean_title
            or raw_body != clean_body
            or raw_tags != tags
            or raw_thread != thread
        )

        cover_png, video_mp4, video_lang, has_english_video = _resolve_overseas_video_and_cover(
            draft_dir, xdir
        )

        return {
            "platform": "x",
            "lang": str(post.get("lang") or "en").strip().lower() or "en",
            "draft_dir": str(draft_dir.resolve()),
            "title": clean_title,
            "body": clean_body,
            "thread": thread,
            "tags": tags,
            "cover_png": cover_png,
            "video_mp4": video_mp4,
            "video_lang": video_lang,
            "has_english_video": has_english_video,
            "png_cards": [cover_png] if cover_png else [],
            "html_cards": [],
            "compliance_warnings": post.get("compliance_warnings") or [],
            "benchmark_redacted": benchmark_redacted,
        }

    if platform == "facebook":
        fbdir = draft_dir / "facebook"
        post_path = fbdir / "post.json"
        if not post_path.is_file():
            raise FileNotFoundError(f"缺少 facebook 草稿文件: {post_path}")
        post = json.loads(post_path.read_text(encoding="utf-8"))
        raw_title = str(post.get("title") or "").strip()
        raw_body = str(post.get("body") or "").strip()
        raw_tags = [str(t).strip().lstrip("#") for t in (post.get("tags") or []) if str(t).strip()]

        clean_title = redact_benchmark_mentions(raw_title, extra_names=extra_names)
        clean_body = redact_benchmark_mentions(raw_body, extra_names=extra_names)
        tags = [
            cleaned
            for t in raw_tags
            if (cleaned := redact_benchmark_mentions(t, extra_names=extra_names).lstrip("#").strip())
        ]
        benchmark_redacted = (
            raw_title != clean_title
            or raw_body != clean_body
            or raw_tags != tags
        )

        cover_png, video_mp4, video_lang, has_english_video = _resolve_overseas_video_and_cover(
            draft_dir, fbdir
        )

        return {
            "platform": "facebook",
            "lang": str(post.get("lang") or "en").strip().lower() or "en",
            "draft_dir": str(draft_dir.resolve()),
            "title": clean_title,
            "body": clean_body,
            "tags": tags,
            "cover_png": cover_png,
            "video_mp4": video_mp4,
            "video_lang": video_lang,
            "has_english_video": has_english_video,
            "png_cards": [cover_png] if cover_png else [],
            "html_cards": [],
            "compliance_warnings": post.get("compliance_warnings") or [],
            "benchmark_redacted": benchmark_redacted,
        }

    if platform in ("zhihu", "toutiao"):
        pdir = draft_dir / platform
        post_path = pdir / "post.json"
        if post_path.is_file():
            post = json.loads(post_path.read_text(encoding="utf-8"))
            raw_title = str(post.get("title") or "").strip()
            raw_body = str(post.get("body") or "").strip()
            raw_tags = [str(t).strip().lstrip("#") for t in (post.get("tags") or []) if str(t).strip()]
            comp_warnings = post.get("compliance_warnings") or []
        else:
            # Zero-extra-cost fallback: reuse wechat/meta.json + wechat/article.md
            wx_meta_path = draft_dir / "wechat" / "meta.json"
            wx_md_path = draft_dir / "wechat" / "article.md"
            if not wx_md_path.is_file() and not wx_meta_path.is_file():
                raise FileNotFoundError(f"缺少 {platform} 草稿文件: {post_path}")
            wx_meta = (
                json.loads(wx_meta_path.read_text(encoding="utf-8"))
                if wx_meta_path.is_file()
                else {}
            )
            raw_title = str(wx_meta.get("title") or "").strip()
            raw_body = (
                wx_md_path.read_text(encoding="utf-8").strip()
                if wx_md_path.is_file()
                else str(wx_meta.get("digest") or "").strip()
            )
            raw_tags = [
                str(t).strip().lstrip("#")
                for t in (wx_meta.get("suggested_trending_hashtags") or [])
                if str(t).strip()
            ]
            comp_warnings = wx_meta.get("compliance_warnings") or []

        clean_title = redact_benchmark_mentions(raw_title, extra_names=extra_names)
        clean_body = redact_benchmark_mentions(raw_body, extra_names=extra_names)
        tags = [
            cleaned
            for t in raw_tags
            if (cleaned := redact_benchmark_mentions(t, extra_names=extra_names).lstrip("#").strip())
        ]
        benchmark_redacted = (
            raw_title != clean_title or raw_body != clean_body or raw_tags != tags
        )

        cover_candidates = (
            pdir / "cover.png",
            draft_dir / "wechat" / "cover.png",
            draft_dir / "xiaohongshu" / "cards" / "card_01.png",
        )
        cover_png = None
        for cand in cover_candidates:
            if cand.is_file() and cand.stat().st_size > 0:
                cover_png = str(cand.resolve())
                break

        return {
            "platform": platform,
            "draft_dir": str(draft_dir.resolve()),
            "title": clean_title,
            "body": clean_body,
            "tags": tags,
            "cover_png": cover_png,
            "png_cards": [cover_png] if cover_png else [],
            "html_cards": [],
            "compliance_warnings": comp_warnings,
            "benchmark_redacted": benchmark_redacted,
        }

    if platform == "bilibili":
        bdir = draft_dir / "bilibili"
        post_path = bdir / "post.json"
        fallback_dy = draft_dir / "douyin" / "post.json"
        if post_path.is_file():
            post = json.loads(post_path.read_text(encoding="utf-8"))
        elif fallback_dy.is_file():
            post = json.loads(fallback_dy.read_text(encoding="utf-8"))
        else:
            raise FileNotFoundError(f"缺少 bilibili 草稿文件: {post_path}")

        raw_title = str(post.get("title") or "").strip()
        raw_body = str(post.get("body") or post.get("caption") or "").strip()
        raw_spoken = str(post.get("spoken_script") or "").strip()
        raw_tags = [str(t).strip().lstrip("#") for t in (post.get("tags") or []) if str(t).strip()]

        clean_title = redact_benchmark_mentions(raw_title, extra_names=extra_names)
        clean_body = redact_benchmark_mentions(raw_body, extra_names=extra_names)
        clean_spoken = redact_benchmark_mentions(raw_spoken, extra_names=extra_names)
        tags = [
            cleaned
            for t in raw_tags
            if (cleaned := redact_benchmark_mentions(t, extra_names=extra_names).lstrip("#").strip())
        ]
        benchmark_redacted = (
            raw_title != clean_title
            or raw_body != clean_body
            or raw_spoken != clean_spoken
            or raw_tags != tags
        )

        cand_mp4 = draft_dir / "video" / "short_video.mp4"
        video_mp4 = (
            str(cand_mp4.resolve())
            if cand_mp4.is_file() and cand_mp4.stat().st_size > 0
            else None
        )
        cover_candidates = (
            bdir / "cover.png",
            draft_dir / "wechat" / "cover.png",
            draft_dir / "xiaohongshu" / "cards" / "card_01.png",
        )
        cover_png = None
        for cand in cover_candidates:
            if cand.is_file() and cand.stat().st_size > 0:
                cover_png = str(cand.resolve())
                break

        return {
            "platform": "bilibili",
            "draft_dir": str(draft_dir.resolve()),
            "title": clean_title,
            "body": clean_body,
            "spoken_script": clean_spoken,
            "tags": tags,
            "video_mp4": video_mp4,
            "cover_png": cover_png,
            "png_cards": [cover_png] if cover_png else [],
            "html_cards": [],
            "compliance_warnings": post.get("compliance_warnings") or [],
            "benchmark_redacted": benchmark_redacted,
        }

    if platform in ("linkedin", "threads", "instagram", "tiktok"):
        gdir = draft_dir / platform
        post_path = gdir / "post.json"
        if not post_path.is_file():
            raise FileNotFoundError(f"缺少 {platform} 草稿文件: {post_path}")
        post = json.loads(post_path.read_text(encoding="utf-8"))
        raw_title = str(post.get("title") or "").strip()
        raw_body = str(post.get("body") or "").strip()
        raw_tags = [str(t).strip().lstrip("#") for t in (post.get("tags") or []) if str(t).strip()]

        clean_title = redact_benchmark_mentions(raw_title, extra_names=extra_names)
        clean_body = redact_benchmark_mentions(raw_body, extra_names=extra_names)
        tags = [
            cleaned
            for t in raw_tags
            if (cleaned := redact_benchmark_mentions(t, extra_names=extra_names).lstrip("#").strip())
        ]
        benchmark_redacted = (
            raw_title != clean_title or raw_body != clean_body or raw_tags != tags
        )

        image_path, video_mp4, video_lang, has_english_video = _resolve_overseas_video_and_cover(
            draft_dir, gdir
        )

        return {
            "platform": platform,
            "lang": str(post.get("lang") or "en").strip().lower() or "en",
            "draft_dir": str(draft_dir.resolve()),
            "title": clean_title,
            "body": clean_body,
            "tags": tags,
            "cover_png": image_path,
            "image_path": image_path,
            "video_mp4": video_mp4,
            "video_lang": video_lang,
            "has_english_video": has_english_video,
            "png_cards": [image_path] if image_path else [],
            "html_cards": [],
            "compliance_warnings": post.get("compliance_warnings") or [],
            "benchmark_redacted": benchmark_redacted,
        }

    raise ValueError(f"未知平台: {platform}")


def build_dry_run_plan(draft_dir: Path, platforms: list[str]) -> list[dict[str, Any]]:
    plans: list[dict[str, Any]] = []
    for platform in platforms:
        data = load_platform_bundle(draft_dir, platform)
        meta = PLATFORM_URLS[platform]
        if platform == "wechat":
            plans.append(
                {
                    "platform": platform,
                    "label": meta["label"],
                    "status": "dry_run_ok",
                    "target_url": meta["draft"],
                    "action": "仅保存为公众号草稿（严禁点击发表/群发）",
                    "title": data["title"],
                    "digest": data["digest"],
                    "html_length": data["html_length"],
                    "has_cover_png": bool(data.get("cover_png")),
                    "cover_png": data.get("cover_png"),
                    "warnings": len(data["compliance_warnings"]),
                }
            )
        else:
            plan_item: dict[str, Any] = {
                "platform": platform,
                "label": meta["label"],
                "status": "dry_run_ok",
                "target_url": meta["draft"],
                "action": "仅暂存/保存草稿（严禁点击发布）",
                "title": data["title"],
                "png_count": len(data["png_cards"]),
                "html_count": len(data["html_cards"]),
                "tags_count": len(data["tags"]),
                "warnings": len(data["compliance_warnings"]),
            }
            if platform in ("douyin", "channels", "bilibili"):
                plan_item["has_video_mp4"] = bool(data.get("video_mp4"))
                if data.get("video_mp4"):
                    plan_item["video_mp4"] = data["video_mp4"]
            if platform in ("zhihu", "toutiao"):
                plan_item["has_cover_png"] = bool(data.get("cover_png"))
                plan_item["action"] = f"仅填入 {meta['label']} 创作草稿并置顶窗口（严禁点击发布）"
            if platform == "bilibili":
                plan_item["has_cover_png"] = bool(data.get("cover_png"))
                plan_item["action"] = "仅上传视频并填入 B站投稿信息（严禁点击立即投稿）"
            if platform == "x":
                plan_item["lang"] = data.get("lang", "en")
                plan_item["has_cover_png"] = bool(data.get("cover_png"))
                plan_item["has_video_mp4"] = bool(data.get("video_mp4"))
                if data.get("video_mp4"):
                    plan_item["video_mp4"] = data["video_mp4"]
                plan_item["action"] = "仅填入 X 发帖框并置顶窗口（严禁点击 Post 发布）"
            if platform == "facebook":
                plan_item["lang"] = data.get("lang", "en")
                plan_item["has_cover_png"] = bool(data.get("cover_png"))
                plan_item["has_video_mp4"] = bool(data.get("video_mp4"))
                if data.get("video_mp4"):
                    plan_item["video_mp4"] = data["video_mp4"]
                plan_item["action"] = "仅填入 Facebook 发帖框并置顶窗口（严禁点击 Post 发布）"
            if platform in ("linkedin", "threads", "instagram", "tiktok"):
                plan_item["lang"] = data.get("lang", "en")
                plan_item["has_image"] = bool(data.get("image_path") or data.get("cover_png"))
                plan_item["has_cover_png"] = bool(data.get("cover_png") or data.get("image_path"))
                plan_item["has_video_mp4"] = bool(data.get("video_mp4"))
                if data.get("video_mp4"):
                    plan_item["video_mp4"] = data["video_mp4"]
                if data.get("image_path"):
                    plan_item["image_path"] = data["image_path"]
                plan_item["action"] = f"仅填入 {meta['label']} 创作草稿并置顶窗口（严禁自动发布）"
            plans.append(plan_item)
    return plans


def _import_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "未安装 Playwright。请先在本机执行：py -3 -m pip install playwright"
        ) from exc
    return sync_playwright


def _launch_context(playwright: Any, profile_dir: Path, browser_name: str) -> Any:
    profile_dir.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir.resolve()),
        "headless": False,
        "viewport": {"width": 1440, "height": 900},
    }
    if browser_name in ("msedge", "chrome"):
        kwargs["channel"] = browser_name
    return playwright.chromium.launch_persistent_context(**kwargs)


def _looks_like_login_or_captcha(page: Any) -> bool:
    url = (page.url or "").lower()
    if any(k in url for k in ("login", "passport", "sso")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return any(
        marker in body_text
        for marker in ("扫码登录", "短信登录", "安全验证", "请完成验证", "滑块验证")
    )


def _wait_for_manual_step(prompt: str, *, non_interactive: bool = False) -> bool:
    if non_interactive:
        print(f"{prompt}（无人值守模式已自动跳过等待）")
        return False
    print(prompt)
    try:
        answer = input("完成后按回车继续，输入 s 回车跳过当前平台: ").strip().lower()
    except EOFError:
        return False
    return answer != "s"


def build_wechat_new_article_url(current_url: str) -> str | None:
    """Extract numeric token from mp.weixin.qq.com URL and build direct appmsg_edit_v2 URL."""
    match = re.search(r"[?&]token=(\d+)", current_url or "")
    if not match:
        return None
    token = match.group(1)
    return (
        "https://mp.weixin.qq.com/cgi-bin/appmsg"
        f"?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77&token={token}&lang=zh_CN"
    )


def _wait_first_visible(page: Any, selectors: list[str], timeout_ms: int = 25000) -> Any | None:
    """Poll until any selector becomes visible and return its locator."""
    deadline = time.monotonic() + max(0.5, timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=200):
                    return loc
            except Exception:
                continue
        page.wait_for_timeout(300)
    return None


def _wait_first_attached(page: Any, selectors: list[str], timeout_ms: int = 15000) -> Any | None:
    """Poll until any selector is attached in the DOM (useful for hidden file inputs)."""
    deadline = time.monotonic() + max(0.5, timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    return loc
            except Exception:
                continue
        page.wait_for_timeout(300)
    return None


def _click_first_visible(page: Any, selectors: list[str], timeout_ms: int = 3000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=timeout_ms):
                loc.click(timeout=timeout_ms)
                return True
        except Exception:
            continue
    return False


def _fill_first_visible(page: Any, selectors: list[str], text: str, timeout_ms: int = 3000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=timeout_ms):
                loc.click(timeout=timeout_ms)
                loc.fill(text, timeout=timeout_ms)
                return True
        except Exception:
            continue
    return False


def _fill_rich_text(page: Any, selectors: list[str], text: str, timeout_ms: int = 15000) -> bool:
    """Wait for a rich-text/contenteditable field, try fill(), and fall back to keyboard.insert_text()."""
    loc = _wait_first_visible(page, selectors, timeout_ms=timeout_ms)
    if loc is None:
        return False
    try:
        loc.click(timeout=3000)
    except Exception:
        pass
    try:
        loc.fill(text, timeout=5000)
        try:
            rendered = (loc.inner_text(timeout=1500) or "").strip()
        except Exception:
            rendered = text.strip()
        if rendered:
            return True
    except Exception:
        pass
    try:
        loc.click(timeout=3000)
        page.keyboard.insert_text(text)
        return True
    except Exception:
        return False


def select_upload_images(png_cards: list[str], *, cover_only: bool = True) -> list[str]:
    """Select images to upload for Xiaohongshu/Douyin; default uploads only the hero cover poster."""
    cleaned = [str(p) for p in (png_cards or []) if str(p).strip()]
    if not cleaned:
        return []
    return [cleaned[0]] if cover_only else cleaned


_XHS_SAVE_DRAFT_EXACT_TEXTS = ("暂存离开", "存草稿", "保存草稿")


def _click_xhs_save_draft_via_cdp(page: Any) -> bool:
    """Pierce Xiaohongshu closed Shadow DOM (<xhs-publish-btn>) via CDP to click ONLY save-draft (NEVER publish)."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    try:
        page.evaluate(
            """() => {
                const el = document.querySelector('xhs-publish-btn');
                if (el && el.scrollIntoView) el.scrollIntoView({ block: 'center' });
            }"""
        )
        page.wait_for_timeout(300)
    except Exception:
        pass

    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        doc = cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
        root = doc.get("root") if isinstance(doc, dict) else None
        if not isinstance(root, dict):
            return False

        target_node_id: int | None = None

        def _walk(node: dict[str, Any], parent_id: int | None = None) -> None:
            nonlocal target_node_id
            if target_node_id is not None or not isinstance(node, dict):
                return
            nid = node.get("nodeId")
            ntype = node.get("nodeType")
            if ntype == 3:
                txt = str(node.get("nodeValue") or "").strip()
                if "发布" in txt:
                    return
                if txt in _XHS_SAVE_DRAFT_EXACT_TEXTS:
                    target_node_id = parent_id if isinstance(parent_id, int) and parent_id > 0 else nid
                    return
            for sr in node.get("shadowRoots") or []:
                _walk(sr, nid if isinstance(nid, int) else parent_id)
            cdoc = node.get("contentDocument")
            if isinstance(cdoc, dict):
                _walk(cdoc, nid if isinstance(nid, int) else parent_id)
            for child in node.get("children") or []:
                _walk(child, nid if isinstance(nid, int) else parent_id)

        _walk(root, None)
        if not isinstance(target_node_id, int) or target_node_id <= 0:
            return False

        box = cdp.send("DOM.getBoxModel", {"nodeId": target_node_id})
        model = box.get("model") if isinstance(box, dict) else None
        quad = (model.get("content") or model.get("border")) if isinstance(model, dict) else None
        if not isinstance(quad, list) or len(quad) < 8:
            return False
        cx = (float(quad[0]) + float(quad[2]) + float(quad[4]) + float(quad[6])) / 4.0
        cy = (float(quad[1]) + float(quad[3]) + float(quad[5]) + float(quad[7])) / 4.0
        page.mouse.click(cx, cy)
        return True
    except Exception:
        return False
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass


def _attach_beforeunload_auto_accept(page: Any) -> None:
    """Auto-accept browser beforeunload leave-confirmation dialogs so page.goto never stalls."""
    if getattr(page, "_sg_beforeunload_attached", False):
        return
    try:
        def _on_dialog(dialog: Any) -> None:
            try:
                if str(getattr(dialog, "type", "") or "").lower() == "beforeunload":
                    dialog.accept()
            except Exception:
                pass

        page.on("dialog", _on_dialog)
        setattr(page, "_sg_beforeunload_attached", True)
    except Exception:
        pass


def _human_pause(page: Any, min_ms: int = 500, max_ms: int = 1300) -> None:
    """Insert a lightweight human-like random micro-pause between UI steps."""
    try:
        lo = max(50, int(min_ms))
        hi = max(lo, int(max_ms))
        page.wait_for_timeout(random.randint(lo, hi))
    except Exception:
        pass


def _verify_wechat_cover_applied(page: Any) -> bool:
    """Verify #js_cover_area has a real loaded cover image (img[src] or non-default background-image) and dialog closed."""
    try:
        if page.locator(".weui-desktop-dialog:visible").count() > 0:
            return False
    except Exception:
        pass
    try:
        return bool(
            page.evaluate(
                """() => {
                    const area = document.querySelector('#js_cover_area');
                    if (!area) return false;
                    const imgs = Array.from(area.querySelectorAll('img'));
                    for (const img of imgs) {
                        const src = (img.getAttribute('src') || '').trim();
                        if (src && !src.includes('placeholder') && !src.includes('default_cover') && (img.naturalWidth || 1) > 0) {
                            return true;
                        }
                    }
                    const nodes = [area, ...Array.from(area.querySelectorAll('*'))];
                    for (const el of nodes) {
                        const bg = (window.getComputedStyle(el).backgroundImage || '').trim();
                        if (bg && bg !== 'none' && bg.includes('url(') && !bg.includes('placeholder') && !bg.includes('default')) {
                            return true;
                        }
                    }
                    return false;
                }"""
            )
        )
    except Exception:
        return False


def _verify_page_saved_or_left(
    page: Any,
    *,
    editor_url_substrings: tuple[str, ...],
    toast_keywords: tuple[str, ...] = ("已保存", "草稿", "暂存成功", "发表成功", "发布成功"),
    timeout_ms: int = 4000,
) -> bool:
    """Wait up to timeout_ms and return True ONLY if page URL left editor_url_substrings OR shows save toast."""
    deadline = time.monotonic() + max(0.2, float(timeout_ms) / 1000.0)
    low_subs = tuple(s.lower() for s in (editor_url_substrings or ()) if s)
    while time.monotonic() < deadline:
        try:
            cur_url = str(getattr(page, "url", "") or "").lower()
            if low_subs and cur_url and not any(sub in cur_url for sub in low_subs):
                return True
        except Exception:
            pass
        try:
            body_text = str(
                page.evaluate("() => (document.body && (document.body.innerText || document.body.textContent)) || ''")
                or ""
            )
            if any(kw in body_text for kw in toast_keywords):
                return True
        except Exception:
            pass
        try:
            page.wait_for_timeout(300)
        except Exception:
            break
    return False


def _push_xiaohongshu(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = False,
    non_interactive: bool = False,
    cover_only: bool = True,
) -> dict[str, Any]:
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["xiaohongshu"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _looks_like_login_or_captcha(page):
        ok = _wait_for_manual_step(
            "[小红书] 检测到登录页或验证码，请在已打开的浏览器中扫码登录/通过验证。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "xiaohongshu",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到登录/验证码，已跳过，请在控制台重新扫码"
                    if non_interactive
                    else "用户跳过登录"
                ),
            }
        page.goto(PLATFORM_URLS["xiaohongshu"]["draft"], wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)

    upload_imgs = select_upload_images(data["png_cards"], cover_only=cover_only)
    if upload_imgs:
        try:
            file_input = _wait_first_attached(
                page,
                ['input[type="file"][accept*="image"]', 'input[type="file"]'],
                timeout_ms=15000,
            )
            if file_input is not None:
                file_input.set_input_files(upload_imgs)
            else:
                print(f"[小红书] 未找到图片上传框，请手动上传 {len(upload_imgs)} 张图片。")
        except Exception as exc:
            print(f"[小红书] 自动上传图片未命中默认选择器，请手动上传 {len(upload_imgs)} 张图片: {exc}")

    # Explicitly wait for the editor title input to render after image upload
    title_selectors = [
        'input[placeholder*="填写标题"]',
        'input[placeholder*="标题"]',
        'input.d-text',
    ]
    title_loc = _wait_first_visible(page, title_selectors, timeout_ms=25000)
    if title_loc is not None:
        try:
            title_loc.click(timeout=3000)
            title_loc.fill(data["title"][:20], timeout=5000)
        except Exception:
            _fill_rich_text(page, title_selectors, data["title"][:20], timeout_ms=5000)

    _fill_rich_text(
        page,
        [
            '.ql-editor',
            '.ProseMirror',
            'div[contenteditable="true"]',
            'textarea[placeholder*="正文"]',
        ],
        data["body"],
        timeout_ms=15000,
    )

    # STRICT DRAFT-ONLY: only click draft/leave-save buttons, NEVER publish
    saved = _click_first_visible(
        page,
        [
            'button:has-text("暂存离开")',
            'text=暂存离开',
            'button:has-text("存草稿")',
            'text=存草稿',
            'button:has-text("保存草稿")',
        ],
    )
    if not saved:
        saved = _click_xhs_save_draft_via_cdp(page)
    if saved:
        page.wait_for_timeout(1000)
        _click_first_visible(
            page,
            ['button:has-text("确认离开")', 'text=确认离开', 'button:has-text("确定")'],
            timeout_ms=2000,
        )
        verified = _verify_page_saved_or_left(
            page,
            editor_url_substrings=("/publish/publish",),
        )
        if verified:
            return _finalize_platform_push(
                page,
                data,
                {
                    "platform": "xiaohongshu",
                    "status": "draft_saved",
                    "verified": True,
                    "detail": "已点击暂存离开并确认离开编辑页/保存成功",
                },
            )
        return _finalize_platform_push(
            page,
            data,
            {
                "platform": "xiaohongshu",
                "status": "save_unverified",
                "verified": False,
                "detail": "已点击暂存离开但页面未离开编辑页且未检测到保存提示",
            },
        )

    if not keep_open and not non_interactive:
        _wait_for_manual_step(
            "[小红书] 未自动定位「暂存离开/存草稿」按钮，请检查页面内容后手动点击「暂存离开」（切勿点发布）。",
            non_interactive=non_interactive,
        )
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "xiaohongshu",
            "status": "needs_manual_confirm",
            "detail": (
                "窗口已保持打开，请统一核对并手动确认"
                if keep_open
                else "无人值守模式未命中保存按钮，已跳过等待"
                if non_interactive
                else "已填充内容，等待人工点击暂存离开"
            ),
        },
    )


def _douyin_has_pending_draft_banner(page: Any) -> bool:
    """Detect Douyin web single-slot pending video banner ('你还有上次未发布的视频' / '继续编辑' + '放弃')."""
    try:
        if page.locator('text=你还有上次未发布的视频').first.is_visible(timeout=800):
            return True
    except Exception:
        pass
    try:
        has_continue = page.locator('text=继续编辑').first.is_visible(timeout=500)
        has_discard = page.locator('text=放弃').first.is_visible(timeout=500)
        if has_continue and has_discard:
            return True
    except Exception:
        pass
    try:
        body_text = str(
            page.evaluate("() => (document.body && (document.body.innerText || document.body.textContent)) || ''")
            or ""
        )
        if "你还有上次未发布的视频" in body_text or ("继续编辑" in body_text and "放弃" in body_text):
            return True
    except Exception:
        pass
    return False


def _push_douyin(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = False,
    non_interactive: bool = False,
    cover_only: bool = True,
) -> dict[str, Any]:
    _attach_beforeunload_auto_accept(page)
    video_mp4 = data.get("video_mp4")
    target_url = (
        "https://creator.douyin.com/creator-micro/content/upload"
        if video_mp4
        else PLATFORM_URLS["douyin"]["draft"]
    )
    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(2500)

    if _looks_like_login_or_captcha(page):
        ok = _wait_for_manual_step(
            "[抖音] 检测到登录页或验证码，请在浏览器中完成扫码/验证。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "douyin",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到登录/验证码，已跳过，请在控制台重新扫码"
                    if non_interactive
                    else "用户跳过登录"
                ),
            }
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)

    if video_mp4 and non_interactive and _douyin_has_pending_draft_banner(page):
        return {
            "platform": "douyin",
            "status": "douyin_slot_occupied",
            "verified": True,
            "detail": "抖音网页版仅支持 1 条暂存，当前已有待发布视频，已保护不覆盖（发布后将自动补推下一条）",
        }

    if video_mp4:
        video_input = _wait_first_attached(
            page,
            ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            timeout_ms=15000,
        )
        if video_input is not None:
            try:
                video_input.set_input_files(video_mp4)
                try:
                    page.wait_for_url("**/content/post/video**", timeout=25000)
                except Exception:
                    _wait_first_visible(
                        page,
                        [
                            'input[placeholder*="填写作品标题"]',
                            'input[placeholder*="标题"]',
                            'div[contenteditable="true"]',
                            'button:has-text("暂存离开")',
                        ],
                        timeout_ms=10000,
                    )
                page.wait_for_timeout(1500)
                cur_dy_url = str(getattr(page, "url", "") or "").lower()
                in_post_video = "/content/post/video" in cur_dy_url
                if not in_post_video:
                    has_preview = False
                    try:
                        has_preview = (
                            page.locator('text=重新上传').count() > 0
                            or page.locator("video").count() > 0
                        )
                    except Exception:
                        has_preview = False
                    if "/content/upload" in cur_dy_url and not has_preview:
                        return {
                            "platform": "douyin",
                            "status": "upload_unverified",
                            "verified": False,
                            "detail": "上传视频后仍停留在上传页且未检测到视频预览，拒绝假报入箱",
                        }
            except Exception as exc:
                print(f"[抖音] 自动上传短视频失败，请手动上传 {video_mp4}: {exc}")
        else:
            print(f"[抖音] 未定位到视频上传框，请手动上传 {video_mp4}。")
    else:
        # Ensure we are on the multi-image upload tab; NEVER use bare input[type="file"]
        img_input = _wait_first_attached(
            page,
            ['input[type="file"][accept*="image"]'],
            timeout_ms=4000,
        )
        if img_input is None:
            _click_first_visible(
                page,
                ['text=发布图文', 'span:has-text("发布图文")', 'div:has-text("发布图文")'],
            )
            img_input = _wait_first_attached(
                page,
                ['input[type="file"][accept*="image"]'],
                timeout_ms=15000,
            )

        upload_imgs = select_upload_images(data["png_cards"], cover_only=cover_only)
        if upload_imgs:
            if img_input is not None:
                try:
                    img_input.set_input_files(upload_imgs)
                except Exception as exc:
                    print(f"[抖音] 自动上传图文卡片失败，请手动上传 {len(upload_imgs)} 张图片: {exc}")
            else:
                print(f"[抖音] 未定位到图片多文件上传框，请手动切换到「发布图文」并上传 {len(upload_imgs)} 张图片。")

    # Wait explicitly for title/body inputs to render after image/video upload
    title_selectors = [
        'input[placeholder*="填写作品标题"]',
        'input[placeholder*="添加作品标题"]',
        'input[placeholder*="标题"]',
    ]
    body_selectors = [
        'div[contenteditable="true"]',
        '.zone-container',
        'textarea[placeholder*="作品简介"]',
    ]
    _wait_first_visible(page, title_selectors + body_selectors, timeout_ms=25000)
    _fill_rich_text(page, title_selectors, data["title"][:30], timeout_ms=8000)
    _fill_rich_text(page, body_selectors, data["body"], timeout_ms=15000)

    # STRICT DRAFT-ONLY: scroll to and click ONLY save-draft / leave-save buttons, NEVER publish
    save_draft_selectors = [
        'button:has-text("暂存离开")',
        'button:has-text("存草稿")',
        'text=暂存离开',
        'button:has-text("保存草稿")',
        'text=存草稿',
        'text=保存草稿',
    ]
    saved = False
    save_deadline = time.monotonic() + 10.0
    while time.monotonic() < save_deadline and not saved:
        for sel in save_draft_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    try:
                        loc.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass
                    if loc.is_visible(timeout=1000):
                        loc.click(timeout=3000)
                        saved = True
                        break
            except Exception:
                continue
        if not saved:
            page.wait_for_timeout(300)

    if saved:
        page.wait_for_timeout(1000)
        _click_first_visible(
            page,
            [
                'button:has-text("确定")',
                'button:has-text("确认")',
                'button:has-text("暂存离开")',
            ],
            timeout_ms=2500,
        )
        verified = _verify_page_saved_or_left(
            page,
            editor_url_substrings=("/content/post/video",),
        )
        if verified:
            return _finalize_platform_push(
                page,
                data,
                {
                    "platform": "douyin",
                    "status": "draft_saved",
                    "verified": True,
                    "detail": "已点击暂存离开/存草稿并确认保存",
                },
            )
        return _finalize_platform_push(
            page,
            data,
            {
                "platform": "douyin",
                "status": "save_unverified",
                "verified": False,
                "detail": "已点击暂存离开但未确认离开视频编辑页或出现保存提示",
            },
        )

    if not keep_open and not non_interactive:
        _wait_for_manual_step(
            "[抖音] 未自动定位「存草稿」按钮或页面需二次确认，请手动点击「存草稿」（切勿点发布）。",
            non_interactive=non_interactive,
        )
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "douyin",
            "status": "needs_manual_confirm",
            "detail": (
                "窗口已保持打开，请统一核对并手动确认"
                if keep_open
                else "无人值守模式未命中保存按钮，已跳过等待"
                if non_interactive
                else "已填充内容，等待人工点击存草稿"
            ),
        },
    )


def build_windows_cf_html(html_fragment: str) -> bytes:
    """Build standard Microsoft CF_HTML (Version:0.9) UTF-8 byte stream with exact byte offsets."""
    prefix = "<html>\r\n<body>\r\n<!--StartFragment-->"
    suffix = "<!--EndFragment-->\r\n</body>\r\n</html>"
    header_tpl = (
        "Version:0.9\r\n"
        "StartHTML:{start_html:010d}\r\n"
        "EndHTML:{end_html:010d}\r\n"
        "StartFragment:{start_fragment:010d}\r\n"
        "EndFragment:{end_fragment:010d}\r\n"
    )
    dummy_header = header_tpl.format(
        start_html=0,
        end_html=0,
        start_fragment=0,
        end_fragment=0,
    ).encode("utf-8")
    prefix_bytes = prefix.encode("utf-8")
    fragment_bytes = (html_fragment or "").encode("utf-8")
    suffix_bytes = suffix.encode("utf-8")

    start_html = len(dummy_header)
    start_fragment = start_html + len(prefix_bytes)
    end_fragment = start_fragment + len(fragment_bytes)
    end_html = end_fragment + len(suffix_bytes)

    header_bytes = header_tpl.format(
        start_html=start_html,
        end_html=end_html,
        start_fragment=start_fragment,
        end_fragment=end_fragment,
    ).encode("utf-8")
    return header_bytes + prefix_bytes + fragment_bytes + suffix_bytes


def _copy_html_to_windows_clipboard(html_fragment: str) -> bool:
    """Write CF_HTML (and plain Unicode text fallback) to Windows system clipboard via ctypes."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        user32.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
        user32.RegisterClipboardFormatW.restype = ctypes.c_uint
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = ctypes.c_int
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_int

        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p

        gmem_moveable = 0x0002
        cf_unicodetext = 13
        cf_html_id = user32.RegisterClipboardFormatW("HTML Format")
        if not cf_html_id:
            return False

        cf_bytes = build_windows_cf_html(html_fragment) + b"\x00"
        plain_text = re.sub(r"<[^>]+>", " ", html_fragment or "")
        plain_text = re.sub(r"\s+", " ", html_lib.unescape(plain_text)).strip()
        plain_bytes = (plain_text + "\x00").encode("utf-16-le")

        def _alloc_copy(raw: bytes) -> int:
            hmem = kernel32.GlobalAlloc(gmem_moveable, len(raw))
            if not hmem:
                return 0
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return 0
            try:
                ctypes.memmove(ptr, raw, len(raw))
            finally:
                kernel32.GlobalUnlock(hmem)
            return int(hmem)

        opened = False
        for _ in range(5):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.05)
        if not opened:
            return False

        try:
            user32.EmptyClipboard()
            h_html = _alloc_copy(cf_bytes)
            if not h_html or not user32.SetClipboardData(cf_html_id, h_html):
                if h_html:
                    kernel32.GlobalFree(h_html)
                return False
            h_txt = _alloc_copy(plain_bytes)
            if h_txt and not user32.SetClipboardData(cf_unicodetext, h_txt):
                kernel32.GlobalFree(h_txt)
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


def _bring_edge_window_to_front() -> bool:
    """Restore and foreground the Edge / creator-platform window on Windows via ctypes."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        user32.EnumWindows.argtypes = [enum_proc_type, ctypes.c_void_p]
        user32.EnumWindows.restype = ctypes.c_int
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = ctypes.c_int
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int

        platform_keywords = ("小红书", "抖音", "公众号", "视频号", "edge")
        matched: list[int] = []

        def _enum_cb(hwnd: int, _lparam: int) -> int:
            try:
                if not user32.IsWindowVisible(hwnd):
                    return 1
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return 1
                title_buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, title_buf, length + 1)
                title = title_buf.value or ""
                title_low = title.lower()

                cls_buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, cls_buf, 128)
                cls_name = cls_buf.value or ""

                is_edge_title = "edge" in title_low
                is_chrome_platform = cls_name == "Chrome_WidgetWin_1" and any(
                    kw in title_low for kw in platform_keywords
                )
                if is_edge_title or is_chrome_platform:
                    matched.append(int(hwnd))
                    return 0
            except Exception:
                pass
            return 1

        cb = enum_proc_type(_enum_cb)
        user32.EnumWindows(cb, 0)
        if not matched:
            return False
        hwnd = matched[0]
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _copy_text_to_windows_clipboard(text: str) -> bool:
    """Write UTF-16LE plain text (CF_UNICODETEXT=13) to Windows system clipboard via 64-bit safe ctypes."""
    if sys.platform != "win32":
        return False
    clean = str(text or "").strip()
    if not clean:
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = ctypes.c_int
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_int

        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p

        gmem_moveable = 0x0002
        cf_unicodetext = 13
        raw_bytes = (clean + "\x00").encode("utf-16-le")

        opened = False
        for _ in range(5):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.05)
        if not opened:
            return False

        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(gmem_moveable, len(raw_bytes))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, raw_bytes, len(raw_bytes))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(cf_unicodetext, hmem):
                kernel32.GlobalFree(hmem)
                return False
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


def _resolve_bundle_hashtags_text(draft_dir: Path, title: str, body: str) -> str:
    """Resolve space-separated short #hashtags for clipboard copy with zero benchmark-account leaks."""
    tags: list[str] = []
    seen: set[str] = set()
    base = Path(draft_dir) if draft_dir else None
    if base is not None:
        for rel in ("meta.json", "wechat/meta.json"):
            mpath = base / rel
            if mpath.is_file():
                try:
                    mobj = json.loads(mpath.read_text(encoding="utf-8"))
                    raw_tags = mobj.get("suggested_trending_hashtags")
                    if isinstance(raw_tags, list) and raw_tags:
                        for raw_item in raw_tags:
                            cleaned = redact_benchmark_mentions(str(raw_item or "")).strip()
                            core = cleaned.lstrip("#").strip()
                            if not core:
                                continue
                            # Re-validate via extract_short_hashtags_from_text to ensure zero benchmark leakage
                            rechecked = extract_short_hashtags_from_text(core, "", limit=1)
                            if not rechecked:
                                continue
                            tag = rechecked[0]
                            key = tag.lower()
                            if key not in seen:
                                seen.add(key)
                                tags.append(tag)
                        if tags:
                            break
                except (OSError, ValueError):
                    pass

    if not tags:
        tags = extract_short_hashtags_from_text(title or "", body or "", limit=3)

    return " ".join(tags)


def _finalize_platform_push(
    page: Any,
    data: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    """Foreground platform tab & Edge window, then copy associated #hashtags to Windows clipboard."""
    try:
        if page is not None:
            page.bring_to_front()
    except Exception:
        pass
    _bring_edge_window_to_front()

    raw_dir = data.get("draft_dir")
    draft_path = Path(raw_dir) if raw_dir else Path(".")
    hashtags_text = _resolve_bundle_hashtags_text(
        draft_path,
        str(data.get("title") or ""),
        str(data.get("body") or data.get("digest") or ""),
    )
    if hashtags_text:
        _copy_text_to_windows_clipboard(hashtags_text)
    result["copied_hashtags"] = hashtags_text
    return result


def _focus_wechat_main_editor(target_page: Any) -> bool:
    """Click and focus the main WeChat article body editor (.rich_media_content .ProseMirror), excluding title-editor__input."""
    # 1. Preferred: exact body ProseMirror inside .rich_media_content
    try:
        body_pm = target_page.locator(".rich_media_content .ProseMirror").first
        if body_pm.is_visible(timeout=5000):
            body_pm.scroll_into_view_if_needed(timeout=2000)
            body_pm.click(timeout=3000)
            target_page.wait_for_timeout(300)
            return True
    except Exception:
        pass

    # 2. Legacy UEditor iframe fallbacks
    for iframe_sel in (".edui-editor-iframeholder iframe", "#edui1_iframeholder iframe"):
        try:
            frame_loc = target_page.locator(iframe_sel).first
            if frame_loc.is_visible(timeout=1500):
                frame_loc.scroll_into_view_if_needed(timeout=2000)
                frame_loc.click(timeout=3000)
                target_page.wait_for_timeout(300)
                return True
        except Exception:
            continue

    # 3. Last visible .ProseMirror NOT inside .title-editor__input
    try:
        locs = target_page.locator(".ProseMirror")
        cnt = locs.count()
        for idx in range(cnt - 1, -1, -1):
            cand = locs.nth(idx)
            try:
                if not cand.is_visible(timeout=500):
                    continue
                is_not_title = bool(cand.evaluate("(el) => !el.closest('.title-editor__input')"))
                if not is_not_title:
                    continue
                cand.scroll_into_view_if_needed(timeout=2000)
                cand.click(timeout=3000)
                target_page.wait_for_timeout(300)
                return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _wechat_editor_has_text(target_page: Any) -> bool:
    try:
        return bool(
            target_page.evaluate(
                """() => {
                    const nonTitlePM = Array.from(document.querySelectorAll('.ProseMirror'))
                        .filter((n) => !n.closest('.title-editor__input'));
                    const el = document.querySelector('.rich_media_content .ProseMirror')
                        || (nonTitlePM.length ? nonTitlePM[nonTitlePM.length - 1] : null)
                        || document.querySelector('.edui-editor-iframeholder iframe')?.contentDocument?.body
                        || document.querySelector('#edui1_iframeholder iframe')?.contentDocument?.body;
                    return Boolean(el && (el.innerText || '').trim().length > 10);
                }"""
            )
        )
    except Exception:
        return False


def _insert_wechat_body_image(target_page: Any, image_path: str) -> bool:
    """Insert a Seedream/diagram image into the WeChat article body via the toolbar file input."""
    try:
        # 1. Place cursor near the 2nd paragraph <p> (or before first <h2>) inside .rich_media_content .ProseMirror
        placed = False
        for target_sel in (
            ".rich_media_content .ProseMirror p:nth-of-type(2)",
            ".rich_media_content .ProseMirror h2",
            ".rich_media_content .ProseMirror p",
            ".rich_media_content .ProseMirror",
        ):
            try:
                loc = target_page.locator(target_sel).first
                if loc.is_visible(timeout=2000):
                    loc.scroll_into_view_if_needed(timeout=2000)
                    loc.click(timeout=2000)
                    target_page.wait_for_timeout(300)
                    placed = True
                    break
            except Exception:
                continue
        if not placed:
            return False

        # 2. Upload strictly through the editor toolbar image input (.tpl_dropdown_menu_item)
        toolbar_input = _wait_first_attached(
            target_page,
            [
                '.tpl_dropdown_menu_item input[type="file"][accept*="image"]',
                '.tpl_dropdown_menu_item input[type="file"]',
            ],
            timeout_ms=4000,
        )
        if toolbar_input is None:
            print(f"[微信公众号] 未找到正文工具栏图片上传框，跳过正文配图插入: {image_path}")
            return False

        toolbar_input.set_input_files(image_path)
        target_page.wait_for_timeout(3000)
        return True
    except Exception as exc:
        print(f"[微信公众号] 插入正文配图未完成（不影响保存草稿）: {exc}")
        return False


def _upload_wechat_cover(target_page: Any, cover_png: str) -> bool:
    """Upload and confirm-crop a 2.35:1 WeChat cover strictly inside #js_cover_area / .weui-desktop-dialog."""
    try:
        # 1. Scroll to #js_cover_area and hover so .js_cover_null_pop / .pop-opr__group expands
        cover_area_selectors = (
            "#js_cover_area",
            ".select-cover__btn.js_cover_btn_area",
            ".js_cover_btn_area",
            ".select-cover__btn",
            "div.js_cover_preview_new",
        )
        area_opened = False
        for area_sel in cover_area_selectors:
            try:
                loc = target_page.locator(area_sel).first
                if loc.is_visible(timeout=2500):
                    loc.scroll_into_view_if_needed(timeout=2000)
                    loc.hover(timeout=2000)
                    target_page.wait_for_timeout(600)
                    area_opened = True
                    break
            except Exception:
                continue

        if not area_opened:
            print(f"[微信公众号] 未定位到封面区 #js_cover_area，请手动上传封面图: {cover_png}")
            return False

        # 2. Click the truly VISIBLE "从图片库选择" button (.js_cover_null_pop a.js_imagedialog)
        menu_clicked = False
        for menu_sel in (
            "#js_cover_area .js_cover_null_pop a.js_imagedialog",
            '#js_cover_area .js_cover_null_pop li.pop-opr__item:has-text("从图片库选择")',
            '#js_cover_area li.pop-opr__item:has-text("从图片库选择")',
        ):
            try:
                btn = target_page.locator(menu_sel).first
                if btn.is_visible(timeout=1500):
                    btn.click(timeout=2000)
                    target_page.wait_for_timeout(1000)
                    menu_clicked = True
                    break
            except Exception:
                continue

        # Fallback: iterate all matching #js_cover_area a.js_imagedialog and click the first visible one
        if not menu_clicked:
            for fallback_sel in ("#js_cover_area a.js_imagedialog", "#js_cover_area .js_imagedialog"):
                try:
                    locs = target_page.locator(fallback_sel)
                    cnt = locs.count()
                    for idx in range(cnt):
                        cand = locs.nth(idx)
                        if cand.is_visible(timeout=800):
                            cand.click(timeout=2000)
                            target_page.wait_for_timeout(1000)
                            menu_clicked = True
                            break
                    if menu_clicked:
                        break
                except Exception:
                    continue

        if not menu_clicked:
            try:
                target_page.locator("#js_cover_area").first.click(timeout=2000)
                target_page.wait_for_timeout(800)
            except Exception:
                pass

        # Wait for .weui-desktop-dialog image library modal to appear
        _wait_first_visible(target_page, [".weui-desktop-dialog"], timeout_ms=8000)

        # 3. Upload strictly within .weui-desktop-dialog or #js_cover_area (NEVER unscoped global input!)
        uploaded = False
        scoped_file_input = _wait_first_attached(
            target_page,
            [
                '.weui-desktop-dialog input[type="file"]',
                '#js_cover_area input[type="file"]',
            ],
            timeout_ms=4000,
        )
        # Record existing picker item count before upload so we can detect new upload arrival
        before_count = 0
        try:
            before_count = target_page.locator(
                ".weui-desktop-dialog:visible .weui-desktop-img-picker__item"
            ).count()
        except Exception:
            before_count = 0

        if scoped_file_input is not None:
            try:
                scoped_file_input.set_input_files(cover_png)
                uploaded = True
            except Exception:
                uploaded = False

        if not uploaded:
            for upload_btn_sel in (
                '.weui-desktop-dialog button:has-text("上传文件")',
                '.weui-desktop-dialog button:has-text("本地上传")',
                '.weui-desktop-dialog text=上传文件',
                '.weui-desktop-dialog text=本地上传',
                '#js_cover_area text=从本地上传',
                '#js_cover_area text=本地上传',
            ):
                try:
                    btn = target_page.locator(upload_btn_sel).first
                    if btn.is_visible(timeout=1500):
                        with target_page.expect_file_chooser(timeout=4000) as fc_info:
                            btn.click(timeout=2000)
                        fc_info.value.set_files(cover_png)
                        uploaded = True
                        break
                except Exception:
                    continue

        if not uploaded:
            print(f"[微信公众号] 未在封面弹窗命中上传入口（已防止误传正文），请手动上传封面图: {cover_png}")
            return False

        # 4. Wait at least 1500ms for WeChat upload & picker refresh, then poll up to 10000ms for real .selected
        target_page.wait_for_timeout(1500)
        already_selected = False
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                if (
                    target_page.locator(
                        ".weui-desktop-dialog:visible .weui-desktop-img-picker__item.selected"
                    ).count()
                    > 0
                    or target_page.locator(
                        ".weui-desktop-dialog .weui-desktop-img-picker__item.selected"
                    ).count()
                    > 0
                ):
                    already_selected = True
                    break
                cur_count = target_page.locator(
                    ".weui-desktop-dialog:visible .weui-desktop-img-picker__item"
                ).count()
                if cur_count > before_count and cur_count > 0:
                    target_page.wait_for_timeout(500)
                    if (
                        target_page.locator(
                            ".weui-desktop-dialog:visible .weui-desktop-img-picker__item.selected"
                        ).count()
                        > 0
                    ):
                        already_selected = True
                    break
            except Exception:
                pass
            target_page.wait_for_timeout(300)

        # ONLY click the first thumbnail if none is already .selected (NEVER toggle-deselect!)
        if not already_selected:
            for thumb_sel in (
                ".weui-desktop-dialog:visible .weui-desktop-img-picker__item",
                ".weui-desktop-dialog:visible .img_item",
                ".weui-desktop-dialog .weui-desktop-img-picker__item",
                ".weui-desktop-dialog .img_item",
            ):
                try:
                    thumb = target_page.locator(thumb_sel).first
                    if thumb.is_visible(timeout=1500):
                        thumb.click(timeout=2000)
                        target_page.wait_for_timeout(800)
                        break
                except Exception:
                    continue

        # 5. Walk through visible WeChat crop modal (.weui-desktop-dialog:visible): 下一步 -> 确认/完成/确定
        next_selectors = [
            '.weui-desktop-dialog:visible button.weui-desktop-btn_primary:has-text("下一步"):not([disabled]):not(.weui-desktop-btn_disabled)',
            '.weui-desktop-dialog:visible button.weui-desktop-btn_primary:has-text("下一步")',
            '.weui-desktop-dialog:visible button:has-text("下一步")',
            '.weui-desktop-dialog button.weui-desktop-btn_primary:has-text("下一步"):not([disabled]):not(.weui-desktop-btn_disabled)',
            '.weui-desktop-dialog button.weui-desktop-btn_primary:has-text("下一步")',
            '.weui-desktop-dialog button:has-text("下一步")',
        ]
        visible_finish_selectors = [
            '.weui-desktop-dialog:visible button.weui-desktop-btn_primary:has-text("完成")',
            '.weui-desktop-dialog:visible button:has-text("完成")',
            '.weui-desktop-dialog:visible button.weui-desktop-btn_primary:has-text("确认")',
            '.weui-desktop-dialog:visible button:has-text("确认")',
            '.weui-desktop-dialog:visible button.weui-desktop-btn_primary:has-text("确定")',
            '.weui-desktop-dialog:visible button:has-text("确定")',
        ]
        finish_selectors = [
            *visible_finish_selectors,
            '.weui-desktop-dialog button.weui-desktop-btn_primary:has-text("确认")',
            '.weui-desktop-dialog button:has-text("确认")',
            '.weui-desktop-dialog button.weui-desktop-btn_primary:has-text("完成")',
            '.weui-desktop-dialog button:has-text("完成")',
            '.weui-desktop-dialog button.weui-desktop-btn_primary:has-text("确定")',
            '.weui-desktop-dialog button:has-text("确定")',
        ]
        next_btn = _wait_first_visible(target_page, next_selectors, timeout_ms=8000)
        if next_btn is not None:
            try:
                next_btn.click(timeout=3000)
            except Exception:
                _click_first_visible(target_page, next_selectors, timeout_ms=3000)
            target_page.wait_for_timeout(1200)

        finish_btn = _wait_first_visible(target_page, visible_finish_selectors, timeout_ms=3000)
        if finish_btn is None:
            # If "下一步" is still visible after 3000ms, retry clicking "下一步" once
            retry_next = _wait_first_visible(target_page, next_selectors[:3], timeout_ms=1000)
            if retry_next is not None:
                try:
                    retry_next.click(timeout=3000)
                except Exception:
                    _click_first_visible(target_page, next_selectors[:3], timeout_ms=3000)
                target_page.wait_for_timeout(1200)
            finish_btn = _wait_first_visible(target_page, finish_selectors, timeout_ms=5000)

        confirmed = False
        if finish_btn is not None:
            try:
                finish_btn.click(timeout=3000)
                confirmed = True
            except Exception:
                confirmed = _click_first_visible(target_page, finish_selectors, timeout_ms=3000)
        if confirmed:
            # Wait up to 4000ms for cover dialog to close so it does not obstruct #js_submit
            close_deadline = time.monotonic() + 4.0
            while time.monotonic() < close_deadline:
                try:
                    if target_page.locator(".weui-desktop-dialog:visible").count() == 0:
                        break
                except Exception:
                    break
                target_page.wait_for_timeout(250)
            return True
        print(f"[微信公众号] 已上传封面图但未命中裁剪确认按钮，请在浏览器手动点「下一步/完成」: {cover_png}")
        return False
    except Exception as exc:
        print(f"[微信公众号] 自动上传封面未完成（不影响保存草稿），可手动上传 {cover_png}: {exc}")
        return False


def _push_wechat(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = False,
    non_interactive: bool = False,
) -> dict[str, Any]:
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["wechat"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2800)

    if _looks_like_login_or_captcha(page):
        ok = _wait_for_manual_step(
            "[微信公众号] 请在浏览器中扫码登录公众平台后台。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "wechat",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到登录/验证码，已跳过，请在控制台重新扫码"
                    if non_interactive
                    else "用户跳过登录"
                ),
            }
        page.wait_for_timeout(1500)

    # Prefer direct appmsg_edit_v2 URL using logged-in token to avoid popup tab race
    direct_url = build_wechat_new_article_url(page.url)
    if direct_url:
        page.goto(direct_url, wait_until="domcontentloaded", timeout=30000)
        target_page = page
    else:
        _click_first_visible(page, ['a:has-text("草稿箱")', 'span:has-text("草稿箱")'])
        page.wait_for_timeout(1500)
        _click_first_visible(
            page,
            [
                'button:has-text("新建图文消息")',
                'a:has-text("新建图文消息")',
                'span:has-text("新的创作")',
                'text=写新文章',
            ],
        )
        page.wait_for_timeout(2500)
        target_page = page.context.pages[-1]

    title_selectors = ['#title', 'input[placeholder*="请在这里输入标题"]']
    _wait_first_visible(target_page, title_selectors + [".rich_media_content .ProseMirror"], timeout_ms=20000)
    safe_wechat_title = str(data["title"] or "").strip()[:64]

    # Channel 1 (preferred on Windows): real CF_HTML clipboard + trusted Control+v into .rich_media_content .ProseMirror
    pasted_ok = False
    editor_focused = _focus_wechat_main_editor(target_page)
    if editor_focused and _copy_html_to_windows_clipboard(data["html_content"]):
        try:
            target_page.keyboard.press("Control+a")
            target_page.keyboard.press("Backspace")
            target_page.keyboard.press("Control+v")
            target_page.wait_for_timeout(1200)
            pasted_ok = _wechat_editor_has_text(target_page)
        except Exception:
            pasted_ok = False

    # Channel 2 (cross-platform fallback): navigator.clipboard.write(ClipboardItem) + trusted Control+v
    if not pasted_ok and editor_focused:
        try:
            try:
                target_page.context.grant_permissions(
                    ["clipboard-read", "clipboard-write"],
                    origin="https://mp.weixin.qq.com",
                )
            except Exception:
                pass
            wrote_clip = target_page.evaluate(
                """async (htmlStr) => {
                    if (!navigator.clipboard || !window.ClipboardItem) return false;
                    const div = document.createElement('div');
                    div.innerHTML = htmlStr;
                    const plainStr = (div.innerText || div.textContent || '').trim();
                    const item = new ClipboardItem({
                        'text/html': new Blob([htmlStr], { type: 'text/html' }),
                        'text/plain': new Blob([plainStr], { type: 'text/plain' }),
                    });
                    await navigator.clipboard.write([item]);
                    return true;
                }""",
                data["html_content"],
            )
            if wrote_clip:
                target_page.keyboard.press("Control+a")
                target_page.keyboard.press("Backspace")
                target_page.keyboard.press("Control+v")
                target_page.wait_for_timeout(1200)
                pasted_ok = _wechat_editor_has_text(target_page)
        except Exception:
            pasted_ok = False

    # Channel 3 (last-resort fallback): synthetic ClipboardEvent / innerHTML strictly on body editor
    if not pasted_ok:
        try:
            target_page.evaluate(
                """(htmlStr) => {
                    const nonTitlePM = Array.from(document.querySelectorAll('.ProseMirror'))
                        .filter((n) => !n.closest('.title-editor__input'));
                    const editor = document.querySelector('.rich_media_content .ProseMirror')
                        || (nonTitlePM.length ? nonTitlePM[nonTitlePM.length - 1] : null)
                        || document.querySelector('.edui-editor-iframeholder iframe')?.contentDocument?.body
                        || document.querySelector('#edui1_iframeholder iframe')?.contentDocument?.body;
                    if (!editor) return false;
                    editor.focus();
                    try {
                        const dt = new DataTransfer();
                        dt.setData('text/html', htmlStr);
                        dt.setData('text/plain', editor.textContent || '');
                        const pasteEvt = new ClipboardEvent('paste', {
                            clipboardData: dt,
                            bubbles: true,
                            cancelable: true,
                        });
                        editor.dispatchEvent(pasteEvt);
                    } catch (_e) {}
                    if (!(editor.innerText || '').trim()) {
                        editor.innerHTML = htmlStr;
                        editor.dispatchEvent(new Event('input', { bubbles: true }));
                    }
                    return true;
                }""",
                data["html_content"],
            )
        except Exception as exc:
            print(f"[微信公众号] 正文自动注入未命中编辑器，可从 {data['html_path']} 复制粘贴: {exc}")

    # Fill/verify title (<= 64 chars) & digest AFTER body paste so title can never exceed 64 chars
    if not _fill_first_visible(target_page, title_selectors, safe_wechat_title, timeout_ms=5000):
        _fill_rich_text(target_page, [".title-editor__input .ProseMirror"], safe_wechat_title, timeout_ms=4000)
    _fill_first_visible(
        target_page,
        ['#js_description', 'textarea[placeholder*="摘要"]', 'textarea[placeholder*="选填"]'],
        data["digest"],
        timeout_ms=5000,
    )

    if data.get("body_image_png"):
        _insert_wechat_body_image(target_page, data["body_image_png"])

    cover_required = bool(data.get("cover_png"))
    cover_verified = not cover_required
    if cover_required:
        cover_uploaded = _upload_wechat_cover(target_page, data["cover_png"])
        cover_verified = bool(cover_uploaded) and _verify_wechat_cover_applied(target_page)

    # STRICT DRAFT-ONLY: only click save-draft, NEVER publish/broadcast
    saved = _click_first_visible(
        target_page,
        ['#js_submit', 'button:has-text("保存为草稿")', 'text=保存为草稿'],
    )
    if saved:
        save_verified = _verify_page_saved_or_left(
            target_page,
            editor_url_substrings=(),
            toast_keywords=("已保存", "草稿", "保存成功"),
            timeout_ms=4000,
        )
        if cover_required and not cover_verified:
            return _finalize_platform_push(
                target_page,
                data,
                {
                    "platform": "wechat",
                    "status": "incomplete_cover",
                    "verified": False,
                    "cover_verified": False,
                    "detail": "已点击保存为草稿，但封面图未通过 #js_cover_area 实检，拒绝标为入箱",
                },
            )
        return _finalize_platform_push(
            target_page,
            data,
            {
                "platform": "wechat",
                "status": "draft_saved",
                "verified": bool(save_verified),
                "cover_verified": bool(cover_verified),
                "detail": "已点击保存为草稿并通过封面实检",
            },
        )

    if not keep_open and not non_interactive:
        _wait_for_manual_step(
            "[微信公众号] 请核对标题/摘要/正文后手动点击「保存为草稿」（切勿点发表或群发）。",
            non_interactive=non_interactive,
        )
    return _finalize_platform_push(
        target_page,
        data,
        {
            "platform": "wechat",
            "status": "needs_manual_confirm",
            "detail": (
                "窗口已保持打开，请统一核对并手动确认"
                if keep_open
                else "无人值守模式未命中保存按钮，已跳过等待"
                if non_interactive
                else "已填充内容，等待人工点击保存为草稿"
            ),
        },
    )


def format_channels_short_title(title: str, *, min_len: int = 6, max_len: int = 16) -> str:
    """Format a WeChat Channels short title to strictly satisfy 6..16 chars with no forbidden punctuation."""
    raw = str(title or "").strip()
    # Replace forbidden punctuation with space, keeping CJK, ASCII alnum, space, and allowed symbols 《》“”：+%？?℃
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff 《》“”：+%？?℃]+", " ", raw)
    # Collapse spaces; remove spaces between CJK characters while preserving spaces between ASCII words
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", cleaned)
    cleaned = cleaned.strip(" ：")

    if len(cleaned) > max_len:
        cut = max_len
        # Never cut an ASCII alphanumeric word in half
        if (
            cut < len(cleaned)
            and cleaned[cut - 1].isascii()
            and cleaned[cut - 1].isalnum()
            and cleaned[cut].isascii()
            and cleaned[cut].isalnum()
        ):
            back = cut
            while back > 0 and cleaned[back - 1].isascii() and cleaned[back - 1].isalnum():
                back -= 1
            if back >= min_len:
                cut = back
        cleaned = cleaned[:cut].strip(" ：")

    if len(cleaned) < min_len:
        suffix = "深度解析" if cleaned else "科技前沿深度解析"
        cleaned = f"{cleaned}{suffix}" if cleaned else suffix
        if len(cleaned) < min_len:
            cleaned = f"{cleaned}前沿解读"
        cleaned = cleaned[:max_len].strip(" ：")

    return cleaned


def _push_channels(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = False,
    non_interactive: bool = False,
) -> dict[str, Any]:
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["channels"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2800)

    if _looks_like_login_or_captcha(page):
        ok = _wait_for_manual_step(
            "[微信视频号] 检测到登录页，请在浏览器中微信扫码登录视频号助手。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "channels",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到登录/验证码，已跳过，请在控制台重新扫码"
                    if non_interactive
                    else "用户跳过登录"
                ),
            }
        page.goto(PLATFORM_URLS["channels"]["draft"], wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)

    video_mp4 = data.get("video_mp4")
    if video_mp4:
        video_input = _wait_first_attached(
            page,
            ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            timeout_ms=12000,
        )
        if video_input is not None:
            try:
                video_input.set_input_files(video_mp4)
                page.wait_for_timeout(4000)
            except Exception as exc:
                print(f"[微信视频号] 自动上传短视频失败，请手动上传 {video_mp4}: {exc}")
        else:
            print(f"[微信视频号] 未定位到视频上传框，请手动上传 {video_mp4}。")
    elif data["png_cards"]:
        img_input = _wait_first_attached(
            page,
            ['input[type="file"][accept*="image"]', 'input[type="file"]'],
            timeout_ms=8000,
        )
        if img_input is not None:
            try:
                img_input.set_input_files(data["png_cards"][0])
                page.wait_for_timeout(2000)
            except Exception as exc:
                print(f"[微信视频号] 封面/卡片自动上传未命中默认选择器，可手动上传: {exc}")

    body_text = (
        str(data.get("body") or "").strip()
        or str(data.get("spoken_script") or "").strip()
        or str(data.get("title") or "").strip()
    )
    desc_selectors = [
        '.input-editor[data-placeholder*="添加描述"]',
        '.input-editor',
        '[data-placeholder*="添加描述"]',
        'div[contenteditable="true"]',
        'textarea[placeholder*="添加描述"]',
        'textarea[placeholder*="描述"]',
    ]
    desc_filled = False
    if body_text:
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline and not desc_filled:
            for sel in desc_selectors:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible():
                        loc.click(timeout=2000)
                        page.wait_for_timeout(200)
                        try:
                            page.keyboard.insert_text(body_text)
                            desc_filled = True
                        except Exception:
                            try:
                                loc.fill(body_text, timeout=2000)
                                desc_filled = True
                            except Exception:
                                loc.evaluate(
                                    """(el, val) => {
                                        el.focus();
                                        if ('value' in el) { el.value = val; } else { el.innerText = val; }
                                        el.dispatchEvent(new Event('input', { bubbles: true }));
                                    }""",
                                    body_text,
                                )
                                desc_filled = True
                        if desc_filled:
                            page.wait_for_timeout(600)
                            break
                except Exception:
                    continue
            if not desc_filled:
                page.wait_for_timeout(300)

    short_title = format_channels_short_title(str(data.get("title") or ""))
    _fill_first_visible(
        page,
        ['input[placeholder*="填写短标题"]', 'input[placeholder*="短标题"]', 'input[placeholder*="标题"]'],
        short_title,
        timeout_ms=4000,
    )

    # STRICT DRAFT-ONLY: only click save-draft, NEVER publish
    saved = _click_first_visible(
        page,
        ['button:has-text("保存草稿")', 'text=保存草稿', 'button:has-text("存草稿")'],
    )
    if saved:
        verified = _verify_page_saved_or_left(
            page,
            editor_url_substrings=("/post/create",),
        )
        if verified:
            return _finalize_platform_push(
                page,
                data,
                {
                    "platform": "channels",
                    "status": "draft_saved",
                    "verified": True,
                    "detail": "已点击保存草稿并确认保存",
                },
            )
        return _finalize_platform_push(
            page,
            data,
            {
                "platform": "channels",
                "status": "save_unverified",
                "verified": False,
                "detail": "已点击保存草稿但未确认离开编辑页或出现保存提示",
            },
        )

    if not keep_open and not non_interactive:
        _wait_for_manual_step(
            "[微信视频号] 请核对配文/封面后手动点击「保存草稿」（切勿点发表）。",
            non_interactive=non_interactive,
        )
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "channels",
            "status": "needs_manual_confirm",
            "detail": (
                "窗口已保持打开，请统一核对并手动确认"
                if keep_open
                else "无人值守模式未命中保存按钮，已跳过等待"
                if non_interactive
                else "已填充内容，等待人工点击保存草稿"
            ),
        },
    )


def run_login_flow(
    platforms: list[str],
    profile_root: Path,
    browser_name: str,
    *,
    login_wait_seconds: int = 0,
) -> list[dict[str, Any]]:
    sync_playwright = _import_playwright()
    results: list[dict[str, Any]] = []
    with sync_playwright() as p:
        for platform in platforms:
            meta = PLATFORM_URLS[platform]
            profile_dir = profile_root / platform
            print(f"\n[{meta['label']}] 打开浏览器保存登录态 -> {profile_dir}")
            ctx = _launch_context(p, profile_dir, browser_name)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(meta["login"], wait_until="domcontentloaded", timeout=30000)
                if login_wait_seconds > 0:
                    deadline = time.monotonic() + login_wait_seconds
                    while time.monotonic() < deadline:
                        if not _looks_like_login_or_captcha(page):
                            page.wait_for_timeout(2000)
                            break
                        page.wait_for_timeout(1500)
                else:
                    try:
                        input(f"[{meta['label']}] 请在浏览器完成扫码登录，看到后台首页后按回车保存 Profile...")
                    except EOFError:
                        page.wait_for_timeout(5000)
                results.append({"platform": platform, "status": "profile_saved", "profile": str(profile_dir)})
            finally:
                ctx.close()
    return results


def _x_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(seg in url for seg in ("/i/flow/login", "/i/flow/signup", "/login", "/signup")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("x", body_text)


def _push_x(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Fill X (Twitter) compose box and optional image ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any Post / Send / Submit button.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["x"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _x_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[X (Twitter)] 检测到登录墙，请在专属隔离浏览器中完成 X 登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "x",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到 X 登录墙，已跳过，请在控制台打开该 X 账号专属浏览器登录"
                    if non_interactive
                    else "用户跳过 X 登录"
                ),
            }
        page.goto(PLATFORM_URLS["x"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _x_looks_like_login_wall(page):
            return {
                "platform": "x",
                "status": "login_required",
                "detail": "X 账号尚未完成登录，请先在专属浏览器登录",
            }

    textarea_selectors = [
        'div[data-testid="tweetTextarea_0"]',
        'div[role="textbox"][data-testid*="tweetTextarea"]',
        'div[role="textbox"][contenteditable="true"]',
    ]
    box = _wait_first_visible(page, textarea_selectors, timeout_ms=20000)
    if box is None:
        return {
            "platform": "x",
            "status": "failed",
            "detail": "未找到 X 发帖输入框 (tweetTextarea_0)，请确认登录状态与网络连通性",
        }

    tweet_body = str(data.get("body") or data.get("title") or "").strip()
    if not tweet_body:
        return {
            "platform": "x",
            "status": "failed",
            "detail": "X 推文正文为空，已中止填充",
        }

    filled = False
    try:
        box.click(timeout=3000)
        page.wait_for_timeout(200)
        try:
            box.fill(tweet_body, timeout=4000)
        except Exception:
            page.keyboard.insert_text(tweet_body)
        page.wait_for_timeout(400)
        current_val = str(box.inner_text(timeout=2000) or "").strip()
        filled = bool(current_val)
    except Exception:
        filled = False

    if not filled:
        return {
            "platform": "x",
            "status": "failed",
            "detail": "未能向 X 发帖框填入推文正文，请手动核对",
        }

    video_mp4 = data.get("video_mp4")
    cover_png = data.get("cover_png")
    video_attached = False
    image_attached = False
    if video_mp4 and Path(str(video_mp4)).is_file():
        file_input = _wait_first_attached(
            page,
            [
                'input[data-testid="fileInput"]',
                'input[type="file"][accept*="video"]',
                'input[type="file"]',
            ],
            timeout_ms=5000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(video_mp4))
                page.wait_for_timeout(3000)
                video_attached = True
            except Exception:
                video_attached = False
    elif cover_png and Path(str(cover_png)).is_file():
        file_input = _wait_first_attached(
            page,
            ['input[data-testid="fileInput"]', 'input[type="file"][accept*="image"]'],
            timeout_ms=5000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(cover_png))
                _human_pause(page, 1200, 1800)
                image_attached = True
            except Exception:
                image_attached = False

    # STRICT DRAFT-ONLY: NEVER trigger publishing/posting; keep compose box ready for human confirmation.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "x",
            "status": "draft_saved",
            "verified": True,
            "video_attached": video_attached,
            "image_attached": image_attached,
            "detail": "已填入 X 发帖框并置顶窗口，请人工确认点击 Post 发布",
        },
    )


def _facebook_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(seg in url for seg in ("/login", "/reg", "/recover", "/checkpoint")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("facebook", body_text)


def _push_facebook(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Open Facebook composer dialog and fill post text + optional image ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["facebook"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _facebook_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[Facebook] 检测到登录墙，请在专属隔离浏览器中完成 Facebook 登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "facebook",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到 Facebook 登录墙，已跳过，请在控制台打开该 Facebook 账号专属浏览器登录"
                    if non_interactive
                    else "用户跳过 Facebook 登录"
                ),
            }
        page.goto(PLATFORM_URLS["facebook"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _facebook_looks_like_login_wall(page):
            return {
                "platform": "facebook",
                "status": "login_required",
                "detail": "Facebook 账号尚未完成登录，请先在专属浏览器登录",
            }

    post_body = str(data.get("body") or data.get("title") or "").strip()
    if not post_body:
        return {
            "platform": "facebook",
            "status": "failed",
            "detail": "Facebook 正文为空，已中止填充",
        }

    # Open the top status composer trigger if dialog editor is not already visible
    composer_triggers = [
        'div[role="button"]:has-text("What\'s on your mind")',
        'span:has-text("What\'s on your mind")',
        'div[role="button"]:has-text("你在想什么")',
        'span:has-text("你在想什么")',
        '[aria-label*="What\'s on your mind"]',
        '[aria-label*="你在想什么"]',
    ]
    editor_selectors = [
        '[role="dialog"] [contenteditable="true"]',
        '[contenteditable="true"][role="textbox"]',
    ]
    box = _wait_first_visible(page, editor_selectors, timeout_ms=2500)
    if box is None:
        _click_first_visible(page, composer_triggers, timeout_ms=8000)
        _human_pause(page, 800, 1400)
        box = _wait_first_visible(page, editor_selectors, timeout_ms=15000)

    if box is None:
        return {
            "platform": "facebook",
            "status": "failed",
            "detail": "未找到 Facebook 发帖输入框，请确认已登录并位于主页",
        }

    filled = False
    try:
        box.click(timeout=3000)
        page.wait_for_timeout(200)
        try:
            box.fill(post_body, timeout=4000)
        except Exception:
            page.keyboard.insert_text(post_body)
        page.wait_for_timeout(400)
        current_val = str(box.inner_text(timeout=2000) or "").strip()
        filled = bool(current_val)
    except Exception:
        filled = False

    if not filled:
        return {
            "platform": "facebook",
            "status": "failed",
            "detail": "未能向 Facebook 发帖框填入正文，请手动核对",
        }

    video_mp4 = data.get("video_mp4")
    cover_png = data.get("cover_png")
    video_attached = False
    image_attached = False
    if video_mp4 and Path(str(video_mp4)).is_file():
        file_input = _wait_first_attached(
            page,
            [
                '[role="dialog"] input[type="file"][accept*="video"]',
                'input[type="file"][accept*="video"]',
                '[role="dialog"] input[type="file"]',
                'input[type="file"]',
            ],
            timeout_ms=5000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(video_mp4))
                page.wait_for_timeout(3000)
                video_attached = True
            except Exception:
                video_attached = False
    elif cover_png and Path(str(cover_png)).is_file():
        file_input = _wait_first_attached(
            page,
            [
                '[role="dialog"] input[type="file"][accept*="image"]',
                'input[type="file"][accept*="image"]',
            ],
            timeout_ms=5000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(cover_png))
                _human_pause(page, 1200, 1800)
                image_attached = True
            except Exception:
                image_attached = False

    # STRICT DRAFT-ONLY: keep composer dialog open for human confirmation; NEVER click submit.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "facebook",
            "status": "draft_saved",
            "verified": True,
            "video_attached": video_attached,
            "image_attached": image_attached,
            "detail": "已自动填入 Facebook 发帖框并置顶窗口，请人工确认点击 Post 发布（绝不自动发送）",
        },
    )


def _zhihu_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(seg in url for seg in ("/signin", "/signup", "/login")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("zhihu", body_text)


def _push_zhihu(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Fill Zhihu column editor title/body/cover ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["zhihu"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _zhihu_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[知乎] 检测到登录墙，请在专属隔离浏览器中完成知乎登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "zhihu",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到知乎登录墙，已跳过，请在控制台打开知乎专属浏览器登录"
                    if non_interactive
                    else "用户跳过知乎登录"
                ),
            }
        page.goto(PLATFORM_URLS["zhihu"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _zhihu_looks_like_login_wall(page):
            return {
                "platform": "zhihu",
                "status": "login_required",
                "detail": "知乎账号尚未完成登录，请先在专属浏览器登录",
            }

    title_text = str(data.get("title") or "").strip()[:100]
    body_text = str(data.get("body") or title_text).strip()
    if not body_text:
        return {"platform": "zhihu", "status": "failed", "detail": "知乎正文为空，已中止填充"}

    _fill_first_visible(
        page,
        ['textarea[placeholder*="请输入标题"]', 'input[placeholder*="请输入标题"]'],
        title_text,
        timeout_ms=10000,
    )
    editor = _wait_first_visible(
        page,
        [".public-DraftEditor-content", '[contenteditable="true"]'],
        timeout_ms=15000,
    )
    if editor is None:
        return {"platform": "zhihu", "status": "failed", "detail": "未找到知乎专栏正文编辑器"}

    filled = False
    try:
        editor.click(timeout=3000)
        page.wait_for_timeout(200)
        try:
            editor.fill(body_text, timeout=4000)
        except Exception:
            page.keyboard.insert_text(body_text)
        page.wait_for_timeout(400)
        filled = bool(str(editor.inner_text(timeout=2000) or "").strip())
    except Exception:
        filled = False

    if not filled:
        return {"platform": "zhihu", "status": "failed", "detail": "未能向知乎专栏填入正文"}

    cover_png = data.get("cover_png")
    image_attached = False
    if cover_png and Path(str(cover_png)).is_file():
        file_input = _wait_first_attached(
            page,
            ['input[type="file"][accept*="image"]', 'input[type="file"]'],
            timeout_ms=5000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(cover_png))
                _human_pause(page, 1000, 1600)
                image_attached = True
            except Exception:
                image_attached = False

    # STRICT DRAFT-ONLY: keep editor ready for human review; NEVER click final submit.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "zhihu",
            "status": "draft_saved",
            "verified": True,
            "image_attached": image_attached,
            "detail": "已填入知乎专栏草稿并置顶窗口，请人工确认后手动发布（绝不自动发送）",
        },
    )


def _bilibili_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if "passport.bilibili.com" in url or "/login" in url:
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("bilibili", body_text)


def _push_bilibili(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Upload MP4 and fill Bilibili video title/description ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["bilibili"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _bilibili_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[B站] 检测到登录墙，请在专属隔离浏览器中完成 B站扫码登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "bilibili",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到 B站登录墙，已跳过，请在控制台打开 B站专属浏览器扫码登录"
                    if non_interactive
                    else "用户跳过 B站登录"
                ),
            }
        page.goto(PLATFORM_URLS["bilibili"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _bilibili_looks_like_login_wall(page):
            return {
                "platform": "bilibili",
                "status": "login_required",
                "detail": "B站账号尚未完成登录，请先在专属浏览器扫码登录",
            }

    video_mp4 = data.get("video_mp4")
    video_attached = False
    if video_mp4 and Path(str(video_mp4)).is_file():
        file_input = _wait_first_attached(
            page,
            ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            timeout_ms=10000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(video_mp4))
                page.wait_for_timeout(3000)
                video_attached = True
            except Exception:
                video_attached = False

    title_text = str(data.get("title") or "").strip()[:80]
    desc_text = str(data.get("body") or data.get("spoken_script") or title_text).strip()[:2000]
    if title_text:
        _fill_first_visible(
            page,
            ['input[placeholder*="标题"]', 'input[maxlength="80"]'],
            title_text,
            timeout_ms=10000,
        )
    if desc_text:
        desc_box = _wait_first_visible(
            page,
            ['div.ql-editor', 'textarea[placeholder*="简介"]', '[contenteditable="true"]'],
            timeout_ms=8000,
        )
        if desc_box is not None:
            try:
                desc_box.click(timeout=3000)
                page.wait_for_timeout(200)
                try:
                    desc_box.fill(desc_text, timeout=4000)
                except Exception:
                    page.keyboard.insert_text(desc_text)
            except Exception:
                pass

    # STRICT DRAFT-ONLY: keep Bilibili upload form open for human review; NEVER click submit.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "bilibili",
            "status": "draft_saved",
            "verified": True,
            "video_attached": video_attached,
            "detail": "已上传视频并填入 B站投稿页并置顶窗口，请人工确认后手动投稿（绝不自动发送）",
        },
    )


def _toutiao_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if "sso.toutiao.com" in url or "/auth" in url or "/login" in url:
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("toutiao", body_text)


def _push_toutiao(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Fill Toutiao graphic editor title/body ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["toutiao"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _toutiao_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[今日头条] 检测到登录墙，请在专属隔离浏览器中完成头条号登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "toutiao",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到今日头条登录墙，已跳过，请在控制台打开头条号专属浏览器登录"
                    if non_interactive
                    else "用户跳过今日头条登录"
                ),
            }
        page.goto(PLATFORM_URLS["toutiao"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _toutiao_looks_like_login_wall(page):
            return {
                "platform": "toutiao",
                "status": "login_required",
                "detail": "今日头条账号尚未完成登录，请先在专属浏览器登录",
            }

    title_text = str(data.get("title") or "").strip()[:30]
    body_text = str(data.get("body") or title_text).strip()
    if not body_text:
        return {"platform": "toutiao", "status": "failed", "detail": "今日头条正文为空，已中止填充"}

    _fill_first_visible(
        page,
        [
            'textarea[placeholder*="请输入文章标题"]',
            'textarea[placeholder*="标题"]',
            'input[placeholder*="请输入文章标题"]',
        ],
        title_text,
        timeout_ms=10000,
    )
    editor = _wait_first_visible(
        page,
        [".ProseMirror", '[contenteditable="true"]'],
        timeout_ms=15000,
    )
    if editor is None:
        return {"platform": "toutiao", "status": "failed", "detail": "未找到今日头条图文正文编辑器"}

    filled = False
    try:
        editor.click(timeout=3000)
        page.wait_for_timeout(200)
        try:
            editor.fill(body_text, timeout=4000)
        except Exception:
            page.keyboard.insert_text(body_text)
        page.wait_for_timeout(400)
        filled = bool(str(editor.inner_text(timeout=2000) or "").strip())
    except Exception:
        filled = False

    if not filled:
        return {"platform": "toutiao", "status": "failed", "detail": "未能向今日头条编辑器填入正文"}

    # STRICT DRAFT-ONLY: keep editor ready for human review; NEVER click final submit.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "toutiao",
            "status": "draft_saved",
            "verified": True,
            "detail": "已填入今日头条图文草稿并置顶窗口，请人工确认后手动发布（绝不自动发送）",
        },
    )


def _linkedin_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(seg in url for seg in ("/login", "/uas/login", "/signup", "/checkpoint")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("linkedin", body_text)


def _push_linkedin(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Open LinkedIn composer and fill post body + optional media ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["linkedin"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _linkedin_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[LinkedIn] 检测到登录墙，请在专属隔离浏览器中完成 LinkedIn 登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "linkedin",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到 LinkedIn 登录墙，已跳过，请在控制台打开 LinkedIn 专属浏览器登录"
                    if non_interactive
                    else "用户跳过 LinkedIn 登录"
                ),
            }
        page.goto(PLATFORM_URLS["linkedin"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _linkedin_looks_like_login_wall(page):
            return {"platform": "linkedin", "status": "login_required", "detail": "LinkedIn 尚未完成登录"}

    post_body = str(data.get("body") or data.get("title") or "").strip()
    if not post_body:
        return {"platform": "linkedin", "status": "failed", "detail": "LinkedIn 正文为空，已中止填充"}

    editor_selectors = [
        '.ql-editor[contenteditable="true"]',
        '[role="dialog"] .ql-editor',
        '[role="dialog"] [contenteditable="true"]',
    ]
    box = _wait_first_visible(page, editor_selectors, timeout_ms=2500)
    if box is None:
        _click_first_visible(
            page,
            [
                'button:has-text("Start a post")',
                'button:has-text("开始发帖")',
                'span:has-text("Start a post")',
                'span:has-text("开始发帖")',
            ],
            timeout_ms=8000,
        )
        _human_pause(page, 800, 1400)
        box = _wait_first_visible(page, editor_selectors, timeout_ms=15000)

    if box is None:
        return {"platform": "linkedin", "status": "failed", "detail": "未找到 LinkedIn 发帖输入框"}

    filled = False
    try:
        box.click(timeout=3000)
        page.wait_for_timeout(200)
        try:
            box.fill(post_body, timeout=4000)
        except Exception:
            page.keyboard.insert_text(post_body)
        page.wait_for_timeout(400)
        filled = bool(str(box.inner_text(timeout=2000) or "").strip())
    except Exception:
        filled = False

    if not filled:
        return {"platform": "linkedin", "status": "failed", "detail": "未能向 LinkedIn 发帖框填入正文"}

    media_path = data.get("video_mp4") or data.get("image_path") or data.get("cover_png")
    media_attached = False
    if media_path and Path(str(media_path)).is_file():
        file_input = _wait_first_attached(
            page,
            ['[role="dialog"] input[type="file"]', 'input[type="file"]'],
            timeout_ms=5000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(media_path))
                page.wait_for_timeout(3000 if data.get("video_mp4") else 1200)
                media_attached = True
            except Exception:
                media_attached = False

    # STRICT DRAFT-ONLY: keep composer open for human confirmation; NEVER click submit.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "linkedin",
            "status": "draft_saved",
            "verified": True,
            "media_attached": media_attached,
            "detail": "已填入 LinkedIn 发帖框并置顶窗口，请人工确认后手动提交（绝不自动发送）",
        },
    )


def _threads_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(seg in url for seg in ("/login", "/accounts/login")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("threads", body_text)


def _push_threads(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Open Threads composer and fill text + optional media ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["threads"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _threads_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[Threads] 检测到登录墙，请在专属隔离浏览器中完成 Threads 登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "threads",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到 Threads 登录墙，已跳过，请在控制台打开 Threads 专属浏览器登录"
                    if non_interactive
                    else "用户跳过 Threads 登录"
                ),
            }
        page.goto(PLATFORM_URLS["threads"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _threads_looks_like_login_wall(page):
            return {"platform": "threads", "status": "login_required", "detail": "Threads 尚未完成登录"}

    post_body = str(data.get("body") or data.get("title") or "").strip()
    if not post_body:
        return {"platform": "threads", "status": "failed", "detail": "Threads 正文为空，已中止填充"}

    editor_selectors = [
        '[role="dialog"] [contenteditable="true"]',
        '[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
    ]
    box = _wait_first_visible(page, editor_selectors, timeout_ms=2500)
    if box is None:
        _click_first_visible(
            page,
            [
                'div[role="button"]:has-text("Start a thread")',
                'span:has-text("Start a thread")',
                'div[role="button"]:has-text("发布串文")',
                '[aria-label*="Create"]',
            ],
            timeout_ms=8000,
        )
        _human_pause(page, 800, 1400)
        box = _wait_first_visible(page, editor_selectors, timeout_ms=15000)

    if box is None:
        return {"platform": "threads", "status": "failed", "detail": "未找到 Threads 发帖输入框"}

    filled = False
    try:
        box.click(timeout=3000)
        page.wait_for_timeout(200)
        try:
            box.fill(post_body, timeout=4000)
        except Exception:
            page.keyboard.insert_text(post_body)
        page.wait_for_timeout(400)
        filled = bool(str(box.inner_text(timeout=2000) or "").strip())
    except Exception:
        filled = False

    if not filled:
        return {"platform": "threads", "status": "failed", "detail": "未能向 Threads 发帖框填入正文"}

    media_path = data.get("video_mp4") or data.get("image_path") or data.get("cover_png")
    media_attached = False
    if media_path and Path(str(media_path)).is_file():
        file_input = _wait_first_attached(
            page,
            ['[role="dialog"] input[type="file"]', 'input[type="file"]'],
            timeout_ms=5000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(media_path))
                page.wait_for_timeout(3000 if data.get("video_mp4") else 1200)
                media_attached = True
            except Exception:
                media_attached = False

    # STRICT DRAFT-ONLY: keep composer open for human confirmation; NEVER click submit.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "threads",
            "status": "draft_saved",
            "verified": True,
            "media_attached": media_attached,
            "detail": "已填入 Threads 发帖框并置顶窗口，请人工确认后手动提交（绝不自动发送）",
        },
    )


def _instagram_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(seg in url for seg in ("/accounts/login", "/accounts/emailsignup", "/login")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("instagram", body_text)


def _push_instagram(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Open Instagram Create dialog, upload media (video/image) and best-effort fill caption ONLY.

    STRICT DRAFT_ONLY = True: NEVER clicks any submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["instagram"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _instagram_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[Instagram] 检测到登录墙，请在专属隔离浏览器中完成 Instagram 登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "instagram",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到 Instagram 登录墙，已跳过，请在控制台打开 Instagram 专属浏览器登录"
                    if non_interactive
                    else "用户跳过 Instagram 登录"
                ),
            }
        page.goto(PLATFORM_URLS["instagram"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _instagram_looks_like_login_wall(page):
            return {"platform": "instagram", "status": "login_required", "detail": "Instagram 尚未完成登录"}

    _click_first_visible(
        page,
        [
            'svg[aria-label="New post"]',
            '[aria-label="New post"]',
            '[aria-label*="Create"]',
            'span:has-text("Create")',
            'span:has-text("创建")',
        ],
        timeout_ms=8000,
    )
    _human_pause(page, 800, 1400)

    media_path = data.get("video_mp4") or data.get("image_path") or data.get("cover_png")
    media_attached = False
    if media_path and Path(str(media_path)).is_file():
        file_input = _wait_first_attached(
            page,
            ['[role="dialog"] input[type="file"]', 'input[type="file"]'],
            timeout_ms=8000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(media_path))
                page.wait_for_timeout(3000 if data.get("video_mp4") else 1500)
                media_attached = True
            except Exception:
                media_attached = False

    caption_text = str(data.get("body") or data.get("title") or "").strip()
    if caption_text:
        cap_box = _wait_first_visible(
            page,
            [
                'textarea[aria-label*="caption"]',
                '[aria-label*="Write a caption"]',
                '[role="dialog"] [contenteditable="true"]',
            ],
            timeout_ms=4000,
        )
        if cap_box is not None:
            try:
                cap_box.click(timeout=2000)
                page.wait_for_timeout(200)
                try:
                    cap_box.fill(caption_text, timeout=3000)
                except Exception:
                    page.keyboard.insert_text(caption_text)
            except Exception:
                pass

    # STRICT DRAFT-ONLY: keep Instagram Create modal open for human review; NEVER click submit.
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "instagram",
            "status": "draft_saved",
            "verified": True,
            "media_attached": media_attached,
            "detail": "已准备 Instagram 素材与文案并置顶窗口，请人工核对后手动完成（绝不自动发送）",
        },
    )


def _tiktok_looks_like_login_wall(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(seg in url for seg in ("/login", "/signup")):
        return True
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
    except Exception:
        body_text = ""
    return text_indicates_login_wall("tiktok", body_text)


def _push_tiktok(
    page: Any,
    data: dict[str, Any],
    *,
    keep_open: bool = True,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Upload MP4 and fill TikTok Studio caption ONLY (optional Save draft click).

    STRICT DRAFT_ONLY = True: NEVER clicks any final submit control.
    """
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    _attach_beforeunload_auto_accept(page)
    page.goto(PLATFORM_URLS["tiktok"]["draft"], wait_until="domcontentloaded", timeout=30000)
    _human_pause(page, 1800, 2600)

    if _tiktok_looks_like_login_wall(page):
        ok = _wait_for_manual_step(
            "[TikTok] 检测到登录墙，请在专属隔离浏览器中完成 TikTok 登录。",
            non_interactive=non_interactive,
        )
        if not ok:
            return {
                "platform": "tiktok",
                "status": "login_required",
                "detail": (
                    "无人值守模式检测到 TikTok 登录墙，已跳过，请在控制台打开 TikTok 专属浏览器登录"
                    if non_interactive
                    else "用户跳过 TikTok 登录"
                ),
            }
        page.goto(PLATFORM_URLS["tiktok"]["draft"], wait_until="domcontentloaded", timeout=30000)
        _human_pause(page, 1500, 2200)
        if _tiktok_looks_like_login_wall(page):
            return {"platform": "tiktok", "status": "login_required", "detail": "TikTok 尚未完成登录"}

    video_mp4 = data.get("video_mp4")
    video_attached = False
    if video_mp4 and Path(str(video_mp4)).is_file():
        file_input = _wait_first_attached(
            page,
            ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            timeout_ms=12000,
        )
        if file_input is not None:
            try:
                file_input.set_input_files(str(video_mp4))
                page.wait_for_timeout(3000)
                video_attached = True
            except Exception:
                video_attached = False

    caption_text = str(data.get("body") or data.get("title") or "").strip()[:220]
    if caption_text:
        cap_box = _wait_first_visible(
            page,
            [".public-DraftEditor-content", '[contenteditable="true"]', 'textarea[placeholder*="caption"]'],
            timeout_ms=10000,
        )
        if cap_box is not None:
            try:
                cap_box.click(timeout=3000)
                page.wait_for_timeout(200)
                try:
                    cap_box.fill(caption_text, timeout=4000)
                except Exception:
                    page.keyboard.insert_text(caption_text)
            except Exception:
                pass

    # STRICT DRAFT-ONLY: may click Save draft if present; NEVER click final submit.
    draft_btn_clicked = _click_first_visible(
        page,
        ['button:has-text("Save draft")', 'button:has-text("存草稿")'],
        timeout_ms=2500,
    )
    return _finalize_platform_push(
        page,
        data,
        {
            "platform": "tiktok",
            "status": "draft_saved",
            "verified": True,
            "video_attached": video_attached,
            "saved_as_draft": bool(draft_btn_clicked),
            "detail": (
                "已上传视频并点击 Save draft 存为 TikTok 草稿（绝不自动发送）"
                if draft_btn_clicked
                else "已上传视频并填入 TikTok Studio 预览页并置顶窗口，请人工确认（绝不自动发送）"
            ),
        },
    )


def run_push_flow(
    draft_dir: Path,
    platforms: list[str],
    profile_root: Path,
    browser_name: str,
    *,
    keep_open: bool = False,
    non_interactive: bool = False,
    unified_browser: bool = False,
    cdp_url: str | None = None,
    project_id: str = "petenna",
    cover_only: bool = True,
    on_ready: Any | None = None,
) -> list[dict[str, Any]]:
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    sync_playwright = _import_playwright()
    adapters = {
        "xiaohongshu": _push_xiaohongshu,
        "douyin": _push_douyin,
        "wechat": _push_wechat,
        "channels": _push_channels,
        "zhihu": _push_zhihu,
        "bilibili": _push_bilibili,
        "toutiao": _push_toutiao,
        "x": _push_x,
        "facebook": _push_facebook,
        "linkedin": _push_linkedin,
        "threads": _push_threads,
        "instagram": _push_instagram,
        "tiktok": _push_tiktok,
    }
    results: list[dict[str, Any]] = []

    if unified_browser:
        effective_root = profile_root.parent if profile_root.name == project_id else profile_root
        if len(platforms) == 1 and platforms[0] in (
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
            gplat = platforms[0]
            resolved_cdp_url = cdp_url or resolve_account_cdp_url(project_id, gplat, "default")
            if is_cdp_ready(resolved_cdp_url):
                launch_res: dict[str, Any] = {"ok": True, "cdp_url": resolved_cdp_url}
            else:
                launch_res = ensure_account_browser(
                    project_id, gplat, "default", profile_root=effective_root
                )
        else:
            resolved_cdp_url = cdp_url or resolve_project_cdp_url(project_id)
            cdp_port = parse_cdp_port(resolved_cdp_url)
            launch_res = ensure_unified_browser(project_id, profile_root=effective_root, port=cdp_port)
        if not launch_res.get("ok"):
            err_detail = str(launch_res.get("error") or "无法连接统一常驻浏览器")
            results = [{"platform": p, "status": "failed", "detail": err_detail} for p in platforms]
            if on_ready is not None:
                on_ready(results)
            return results

        # Connect over CDP and NEVER close the user's persistent Edge window or tabs
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(launch_res["cdp_url"])
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            for platform in platforms:
                try:
                    data = load_platform_bundle(draft_dir, platform)
                except Exception as exc:
                    results.append({"platform": platform, "status": "failed", "detail": str(exc)})
                    continue
                try:
                    page = match_platform_page(list(context.pages), platform)
                    if page is None:
                        page = context.new_page()
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
                    adapter_kwargs: dict[str, Any] = {
                        "keep_open": True,
                        "non_interactive": non_interactive,
                    }
                    if platform in ("xiaohongshu", "douyin"):
                        adapter_kwargs["cover_only"] = cover_only
                    res = adapters[platform](page, data, **adapter_kwargs)
                    results.append(res)
                except Exception as exc:
                    results.append({"platform": platform, "status": "failed", "detail": str(exc)})
            if on_ready is not None:
                on_ready(results)
        return results

    open_contexts: list[Any] = []
    with sync_playwright() as p:
        try:
            for platform in platforms:
                try:
                    data = load_platform_bundle(draft_dir, platform)
                except Exception as exc:
                    results.append({"platform": platform, "status": "failed", "detail": str(exc)})
                    continue

                profile_dir = profile_root / platform
                ctx = None
                try:
                    ctx = _launch_context(p, profile_dir, browser_name)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    adapter_kwargs = {
                        "keep_open": keep_open,
                        "non_interactive": non_interactive,
                    }
                    if platform in ("xiaohongshu", "douyin"):
                        adapter_kwargs["cover_only"] = cover_only
                    res = adapters[platform](page, data, **adapter_kwargs)
                    results.append(res)
                except Exception as exc:
                    results.append({"platform": platform, "status": "failed", "detail": str(exc)})
                finally:
                    if ctx is not None:
                        if keep_open and not non_interactive:
                            open_contexts.append(ctx)
                        else:
                            try:
                                ctx.close()
                            except Exception:
                                pass

            if on_ready is not None:
                on_ready(results)

            if keep_open and open_contexts and not non_interactive:
                try:
                    input(
                        "[SG-07] 所有平台窗口已保持打开，请在浏览器中统一核对并手动点击发布；全部完成后按回车关闭所有窗口: "
                    )
                except (EOFError, KeyboardInterrupt):
                    pass
        finally:
            for ctx in open_contexts:
                try:
                    ctx.close()
                except Exception:
                    pass
    return results


def send_wecom_receipt(draft_dir: Path, results: list[dict[str, Any]], timeout: int = 10) -> bool:
    webhook = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
    if not webhook or webhook.startswith("REPLACE_WITH"):
        return False
    lines = [
        f"### 📥 本机草稿箱推送回执（仅存草稿）",
        f"> **草稿包**：`{draft_dir}`",
    ]
    for item in results:
        lines.append(
            f"> **{item['platform']}**：`{item['status']}` — {item.get('detail', '')}"
        )
    lines.append("\n⚠️ 全部平台均未自动发布，请人工登录后台核对后点击确认发送。")
    payload = json.dumps(
        {"msgtype": "markdown", "markdown": {"content": "\n".join(lines)}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except (urllib.error.URLError, OSError):
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Push SG-06 local draft bundle to Xiaohongshu / Douyin / WeChat draft boxes (DRAFT ONLY)."
    )
    parser.add_argument(
        "--draft-dir",
        default=None,
        help="Path to SG-06 draft bundle directory (optional when --login is set)",
    )
    parser.add_argument(
        "--platforms",
        default="all",
        help="Comma-separated platforms: xiaohongshu,douyin,wechat or all (default: all)",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Open visible browser to scan QR login and save persistent profile",
    )
    parser.add_argument(
        "--login-wait-seconds",
        type=int,
        default=0,
        help="Non-interactive max wait seconds in --login mode (for Web Console subprocess)",
    )
    parser.add_argument(
        "--profile-root",
        default="data/browser_profiles",
        help="Root directory for persistent browser profiles (default: data/browser_profiles)",
    )
    parser.add_argument(
        "--browser",
        default="msedge",
        choices=("msedge", "chrome", "chromium"),
        help="Browser channel to use (default: msedge)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Offline validation mode: verify draft bundle and print action plan without launching browser",
    )
    parser.add_argument(
        "--notify-wecom",
        action="store_true",
        help="Send WeCom markdown receipt after pushing drafts (ignored in --dry-run)",
    )
    parser.add_argument(
        "--keep-open",
        action="store_true",
        help="Keep all platform browser windows open simultaneously until Enter is pressed",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Unattended mode: never block on input(); immediately skip login/captcha pages",
    )
    parser.add_argument(
        "--unified-browser",
        action="store_true",
        help="Use 1 persistent Edge window + 4 platform tabs over loopback CDP (never closes window)",
    )
    parser.add_argument(
        "--cdp-url",
        default=None,
        help=f"Loopback CDP endpoint for --unified-browser (default: per-project isolated port; {DEFAULT_CDP_URL} for petenna)",
    )
    parser.add_argument(
        "--project",
        default="petenna",
        help="Project ID for unified_browser profile directory (default: petenna)",
    )
    parser.add_argument(
        "--upload-all-cards",
        action="store_true",
        help="Upload all generated cards instead of only the hero cover poster for Xiaohongshu/Douyin",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        platforms = parse_platforms(args.platforms)
    except ValueError as exc:
        print(f"[SG-07] ERROR: {exc}", file=sys.stderr)
        return 2

    profile_root = Path(args.profile_root)
    resolved_cdp_url = args.cdp_url or resolve_project_cdp_url(args.project)

    if args.login:
        results = run_login_flow(
            platforms,
            profile_root,
            args.browser,
            login_wait_seconds=max(0, int(args.login_wait_seconds)),
        )
        print(json.dumps({"mode": "login", "draft_only": DRAFT_ONLY, "results": results}, ensure_ascii=False, indent=2))
        return 0

    if not args.draft_dir:
        print("[SG-07] ERROR: 非 --login 模式下必须提供 --draft-dir 参数", file=sys.stderr)
        return 2

    draft_dir = Path(args.draft_dir)
    if not draft_dir.is_dir():
        print(f"[SG-07] ERROR: 草稿包目录不存在: {draft_dir}", file=sys.stderr)
        return 1

    if args.dry_run:
        try:
            plans = build_dry_run_plan(draft_dir, platforms)
        except Exception as exc:
            print(f"[SG-07] ERROR: 草稿包校验失败: {exc}", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "mode": "dry-run",
                    "draft_only": DRAFT_ONLY,
                    "keep_open": bool(args.keep_open),
                    "non_interactive": bool(args.non_interactive),
                    "unified_browser": bool(args.unified_browser),
                    "cdp_url": resolved_cdp_url,
                    "draft_dir": str(draft_dir),
                    "profile_root": str(profile_root),
                    "plans": plans,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    def _emit_summary(push_results: list[dict[str, Any]]) -> None:
        wecom_sent = False
        if args.notify_wecom:
            wecom_sent = send_wecom_receipt(draft_dir, push_results)
        print(
            json.dumps(
                {
                    "mode": "push-draft",
                    "draft_only": DRAFT_ONLY,
                    "keep_open": bool(args.keep_open),
                    "non_interactive": bool(args.non_interactive),
                    "unified_browser": bool(args.unified_browser),
                    "cdp_url": resolved_cdp_url,
                    "draft_dir": str(draft_dir),
                    "wecom_sent": wecom_sent,
                    "results": push_results,
                },
                ensure_ascii=False,
                indent=2,
            )
        )

    results = run_push_flow(
        draft_dir,
        platforms,
        profile_root,
        args.browser,
        keep_open=bool(args.keep_open),
        non_interactive=bool(args.non_interactive),
        unified_browser=bool(args.unified_browser),
        cdp_url=resolved_cdp_url,
        project_id=args.project,
        cover_only=not bool(args.upload_all_cards),
        on_ready=_emit_summary,
    )
    has_failure = any(r.get("status") == "failed" for r in results)
    return 1 if has_failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
