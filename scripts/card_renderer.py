"""3:4 (1080x1440) Chinese visual card HTML renderer, optional headless PNG capture,
and Markdown-to-WeChat inline-CSS HTML converter (pure Python 3 stdlib)."""

from __future__ import annotations

import concurrent.futures
import html
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable


CARD_WIDTH = 1080
CARD_HEIGHT = 1440
WECHAT_COVER_WIDTH = 900
WECHAT_COVER_HEIGHT = 383
WECHAT_DIAGRAM_WIDTH = 1080
WECHAT_DIAGRAM_HEIGHT = 640
OVERSEAS_LANDSCAPE_WIDTH = 1200
OVERSEAS_LANDSCAPE_HEIGHT = 675
OVERSEAS_PORTRAIT_WIDTH = 1080
OVERSEAS_PORTRAIT_HEIGHT = 1440
OVERSEAS_PORTRAIT_PLATFORMS = frozenset({"instagram", "tiktok"})
EDITORIAL_DIAGRAM_TYPES = ("flow", "compare", "matrix")

FONT_STACK = (
    '"PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", '
    '"Noto Sans CJK SC", "Source Han Sans SC", sans-serif'
)
OVERSEAS_FONT_STACK = (
    '"Inter", "Segoe UI", "Helvetica Neue", Arial, sans-serif'
)
WECHAT_FONT_STACK = (
    "-apple-system, BlinkMacSystemFont, PingFang SC, Hiragino Sans GB, Microsoft YaHei, sans-serif"
)
MONO_FONT_STACK = 'ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace'

THEMES: dict[str, dict[str, str]] = {
    "cinematic_poster": {
        "mode": "cinematic",
        "bg": "linear-gradient(160deg, #0a101c 0%, #131e33 55%, #1c2438 100%)",
        "surface": "rgba(15, 23, 40, 0.90)",
        "border": "rgba(245, 193, 108, 0.26)",
        "shadow": "0 24px 64px rgba(4, 8, 16, 0.55)",
        "accent": "#f5c16c",
        "accent_soft": "rgba(245, 193, 108, 0.14)",
        "ink": "#ffffff",
        "muted": "#d8deea",
        "badge_bg": "rgba(245, 193, 108, 0.20)",
        "badge_fg": "#fde6b5",
        "badge_border": "rgba(245, 193, 108, 0.52)",
    },
    "warm_cream": {
        "mode": "magazine",
        "bg": "linear-gradient(155deg, #fffdf7 0%, #fef4e4 52%, #fbead6 100%)",
        "surface": "rgba(255, 255, 255, 0.95)",
        "border": "rgba(200, 109, 59, 0.16)",
        "shadow": "0 22px 56px rgba(92, 58, 28, 0.08)",
        "accent": "#c86d3b",
        "accent_soft": "#fff4e8",
        "ink": "#2b211b",
        "muted": "#6d5c50",
        "badge_bg": "#c86d3b",
        "badge_fg": "#ffffff",
        "badge_border": "rgba(200, 109, 59, 0.25)",
    },
    "soft_rose": {
        "mode": "magazine",
        "bg": "linear-gradient(155deg, #fff7f9 0%, #ffe9f0 52%, #fff4ef 100%)",
        "surface": "rgba(255, 255, 255, 0.95)",
        "border": "rgba(217, 91, 122, 0.16)",
        "shadow": "0 22px 56px rgba(120, 38, 60, 0.08)",
        "accent": "#d95b7a",
        "accent_soft": "#fff0f4",
        "ink": "#2b1e24",
        "muted": "#6d5762",
        "badge_bg": "#d95b7a",
        "badge_fg": "#ffffff",
        "badge_border": "rgba(217, 91, 122, 0.25)",
    },
}

THEME_ALIASES = {
    "cyber_ai": "cinematic_poster",
    "neo_quantum": "cinematic_poster",
    "neon_coral": "cinematic_poster",
    "douyin": "cinematic_poster",
    "xhs": "warm_cream",
    "peach_blush": "soft_rose",
    "mint_fresh": "warm_cream",
}


def _resolve_theme(theme: str | None) -> tuple[str, dict[str, str]]:
    key = (theme or "cinematic_poster").strip()
    canonical = THEME_ALIASES.get(key, key)
    if canonical not in THEMES:
        canonical = "cinematic_poster"
    return canonical, THEMES[canonical]


def infer_diagram_type(
    title: str,
    points: Iterable[str] | None,
    page_index: int = 2,
) -> str:
    """Infer editorial infographic layout ('flow' | 'compare' | 'matrix') from content semantics."""
    combined = f"{title or ''} " + " ".join(str(p) for p in (points or []))
    lowered = combined.lower()
    if any(kw in lowered for kw in ("对比", "vs", "区别", "传统", "之前", "前后")):
        return "compare"
    if any(kw in combined for kw in ("步", "流程", "怎么", "攻略", "路径", "教程", "→")):
        return "flow"
    idx = max(0, int(page_index) - 2)
    return EDITORIAL_DIAGRAM_TYPES[idx % len(EDITORIAL_DIAGRAM_TYPES)]


def _editorial_palette(theme_name: str) -> dict[str, str]:
    """Restrained high-contrast editorial tokens (4px grid, 1px hairlines, zero heavy shadows)."""
    if theme_name == "soft_rose":
        accent = "#be4b68"
        accent_tint = "#fdf2f5"
    elif theme_name == "warm_cream":
        accent = "#b85d2b"
        accent_tint = "#fcf5ee"
    else:
        accent = "#b45309"
        accent_tint = "#fdf7ed"
    return {
        "canvas": "#f7f6f2",
        "surface": "#ffffff",
        "subtle": "#f3f2ed",
        "hairline": "#d6d3cb",
        "ink": "#18181b",
        "muted": "#52525b",
        "accent": accent,
        "accent_tint": accent_tint,
    }


def _split_compare_pairs(raw_points: list[str]) -> tuple[list[str], list[str]]:
    """Split points into (left_pain_points, right_better_points) for editorial compare matrix."""
    left: list[str] = []
    right: list[str] = []
    splitter = re.compile(r"\s*(?:vs\.?|VS\.?|→|->)\s*")
    for pt in raw_points:
        parts = splitter.split(pt, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            left.append(parts[0].strip())
            right.append(parts[1].strip())
        elif "：" in pt or ":" in pt:
            sep = "：" if "：" in pt else ":"
            head, tail = pt.split(sep, 1)
            if head.strip() and tail.strip():
                left.append(head.strip())
                right.append(tail.strip())
            else:
                (left if len(left) <= len(right) else right).append(pt)
        else:
            (left if len(left) <= len(right) else right).append(pt)
    if not left and raw_points:
        left = raw_points[:2]
    if not right and raw_points:
        right = raw_points[len(left) :] or raw_points[:2]
    return left[:4], right[:4]


def _render_editorial_inner_card(
    diagram_type: str,
    *,
    safe_title: str,
    safe_subtitle: str,
    raw_points: list[str],
    safe_brand: str,
    page_label: str,
    progress_pct: int,
    theme_name: str,
    logo_uri: str | None,
    safe_badge: str,
) -> str:
    """Render a diagram-design inspired 1080x1440 editorial infographic card (flow/compare/matrix)."""
    ep = _editorial_palette(theme_name)
    escaped_points = [html.escape(p) for p in raw_points]
    tag_map = {
        "flow": "FLOW · 步骤拆解",
        "compare": "COMPARE · 核心对比",
        "matrix": "MATRIX · 核心拆解",
    }
    mode_tag = tag_map.get(diagram_type, "FLOW · 步骤拆解")

    logo_img = (
        f'<img src="{logo_uri}" alt="logo" style="width:36px;height:36px;border-radius:8px;'
        f'object-fit:cover;border:1px solid {ep["hairline"]};margin-right:12px;" />'
        if logo_uri
        else ""
    )
    badge_span = (
        f'<span style="display:inline-block;padding:4px 12px;border-radius:4px;'
        f'border:1px solid {ep["hairline"]};background:{ep["subtle"]};color:{ep["muted"]};'
        f'font-size:20px;font-weight:600;margin-left:12px;">{safe_badge}</span>'
        if safe_badge
        else ""
    )
    subtitle_html = (
        f'<p style="margin:12px 0 0 0;font-size:26px;line-height:1.5;color:{ep["muted"]};">'
        f"{safe_subtitle}</p>"
        if safe_subtitle
        else ""
    )

    if diagram_type == "flow":
        nodes = escaped_points[:4] or ["梳理核心步骤与关键执行动作"]
        down_arrow_svg = (
            f'<div style="display:flex;justify-content:center;padding:6px 0;">'
            f'<svg width="24" height="28" viewBox="0 0 24 28" fill="none">'
            f'<line x1="12" y1="2" x2="12" y2="22" stroke="{ep["accent"]}" stroke-width="1.5" />'
            f'<polyline points="7,17 12,23 17,17" fill="none" stroke="{ep["accent"]}" stroke-width="1.5" '
            f'stroke-linecap="round" stroke-linejoin="round" />'
            f"</svg></div>"
        )
        node_blocks: list[str] = []
        for idx, pt in enumerate(nodes, start=1):
            node_blocks.append(
                f'<div style="display:flex;align-items:flex-start;gap:20px;padding:24px 28px;'
                f'background:{ep["surface"]};border:1px solid {ep["hairline"]};border-radius:8px;">'
                f'<div style="flex:0 0 auto;width:52px;height:52px;border-radius:6px;'
                f'border:1px solid {ep["accent"]};background:{ep["accent_tint"]};color:{ep["accent"]};'
                f'display:flex;align-items:center;justify-content:center;'
                f'font-family:{MONO_FONT_STACK};font-size:24px;font-weight:700;">{idx:02d}</div>'
                f'<div style="flex:1;font-size:28px;line-height:1.55;color:{ep["ink"]};font-weight:500;">{pt}</div>'
                f"</div>"
            )
        diagram_body = f'<div style="margin-top:32px;">{down_arrow_svg.join(node_blocks)}</div>'

    elif diagram_type == "compare":
        left_raw, right_raw = _split_compare_pairs(raw_points)
        left_items = [html.escape(p) for p in left_raw] or ["凭感觉零散执行，耗时长"]
        right_items = [html.escape(p) for p in right_raw] or ["结构化拆解流程，稳定高效"]
        cross_svg = (
            f'<svg width="20" height="20" viewBox="0 0 20 20" fill="none">'
            f'<line x1="5" y1="5" x2="15" y2="15" stroke="{ep["muted"]}" stroke-width="1.5" stroke-linecap="round" />'
            f'<line x1="15" y1="5" x2="5" y2="15" stroke="{ep["muted"]}" stroke-width="1.5" stroke-linecap="round" />'
            f"</svg>"
        )
        check_svg = (
            f'<svg width="20" height="20" viewBox="0 0 20 20" fill="none">'
            f'<polyline points="4,10 8,14 16,6" fill="none" stroke="{ep["accent"]}" stroke-width="1.5" '
            f'stroke-linecap="round" stroke-linejoin="round" />'
            f"</svg>"
        )
        left_rows = "".join(
            f'<div style="padding:20px 0;border-top:1px solid {ep["hairline"]};'
            f'display:flex;align-items:flex-start;gap:12px;font-size:25px;line-height:1.55;color:{ep["muted"]};">'
            f'<span style="flex:0 0 auto;margin-top:4px;">{cross_svg}</span><span>{it}</span></div>'
            for it in left_items
        )
        right_rows = "".join(
            f'<div style="padding:20px 0;border-top:1px solid {ep["hairline"]};'
            f'display:flex;align-items:flex-start;gap:12px;font-size:25px;line-height:1.55;color:{ep["ink"]};font-weight:500;">'
            f'<span style="flex:0 0 auto;margin-top:4px;">{check_svg}</span><span>{it}</span></div>'
            for it in right_items
        )
        diagram_body = (
            f'<div style="margin-top:32px;display:grid;grid-template-columns:1fr 1fr;gap:20px;">'
            f'<div style="padding:24px;background:{ep["subtle"]};border:1px solid {ep["hairline"]};border-radius:8px;">'
            f'<div style="display:flex;align-items:center;gap:8px;font-size:22px;font-weight:700;'
            f'color:{ep["muted"]};margin-bottom:16px;">{cross_svg}<span>常见做法 / 痛点</span></div>'
            f"{left_rows}</div>"
            f'<div style="padding:24px;background:{ep["surface"]};border:1px solid {ep["accent"]};border-radius:8px;">'
            f'<div style="display:flex;align-items:center;gap:8px;font-size:22px;font-weight:700;'
            f'color:{ep["accent"]};margin-bottom:16px;">{check_svg}<span>更优解 / 升级后</span></div>'
            f"{right_rows}</div>"
            f"</div>"
        )

    else:
        cells = escaped_points[:4] or ["拆解核心维度与可执行要点"]
        marker_svg = (
            f'<svg width="16" height="16" viewBox="0 0 16 16" fill="none">'
            f'<rect x="2" y="2" width="12" height="12" rx="2" stroke="{ep["accent"]}" stroke-width="1.2" />'
            f'<circle cx="8" cy="8" r="2" fill="{ep["accent"]}" />'
            f"</svg>"
        )
        cell_blocks = "".join(
            f'<div style="padding:28px 24px;background:{ep["surface"]};border:1px solid {ep["hairline"]};'
            f'border-radius:8px;display:flex;flex-direction:column;justify-content:space-between;min-height:280px;">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;'
            f'padding-bottom:16px;border-bottom:1px solid {ep["hairline"]};">'
            f'<span style="font-family:{MONO_FONT_STACK};font-size:24px;font-weight:700;'
            f'color:{ep["accent"]};">{idx:02d}</span>{marker_svg}</div>'
            f'<div style="margin-top:20px;font-size:26px;line-height:1.58;color:{ep["ink"]};font-weight:500;">'
            f"{pt}</div>"
            f"</div>"
            for idx, pt in enumerate(cells, start=1)
        )
        diagram_body = (
            f'<div style="margin-top:32px;display:grid;grid-template-columns:1fr 1fr;gap:20px;">'
            f"{cell_blocks}</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: {CARD_WIDTH}px;
      height: {CARD_HEIGHT}px;
      overflow: hidden;
      font-family: {FONT_STACK};
      background: {ep["canvas"]};
      color: {ep["ink"]};
    }}
  </style>
</head>
<body>
  <div data-diagram-type="{diagram_type}"
       style="width:{CARD_WIDTH}px;height:{CARD_HEIGHT}px;padding:48px;display:flex;flex-direction:column;justify-content:space-between;">
    <div style="width:100%;height:100%;padding:48px;background:{ep["surface"]};border:1px solid {ep["hairline"]};
                border-radius:12px;display:flex;flex-direction:column;justify-content:space-between;">
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;
                    padding-bottom:20px;border-bottom:1px solid {ep["hairline"]};">
          <div style="display:flex;align-items:center;">
            <span style="font-family:{MONO_FONT_STACK};font-size:21px;font-weight:700;
                         letter-spacing:1.2px;color:{ep["accent"]};">{mode_tag}</span>
            {badge_span}
          </div>
          <span style="font-family:{MONO_FONT_STACK};font-size:22px;font-weight:600;color:{ep["muted"]};">
            {page_label}
          </span>
        </div>
        <h2 style="margin:28px 0 0 0;font-size:48px;line-height:1.26;font-weight:800;
                   color:{ep["ink"]};letter-spacing:-0.4px;">
          {safe_title}
        </h2>
        {subtitle_html}
        {diagram_body}
      </div>
      <div style="padding-top:20px;border-top:1px solid {ep["hairline"]};">
        <div style="display:flex;justify-content:space-between;align-items:center;
                    font-size:22px;color:{ep["muted"]};margin-bottom:12px;">
          <div style="display:flex;align-items:center;">
            {logo_img}
            <span style="font-weight:700;color:{ep["ink"]};">{safe_brand}</span>
          </div>
          <span style="font-family:{MONO_FONT_STACK};font-weight:600;color:{ep["accent"]};">{page_label}</span>
        </div>
        <div style="width:100%;height:4px;background:{ep["subtle"]};overflow:hidden;">
          <div style="width:{progress_pct}%;height:100%;background:{ep["accent"]};"></div>
        </div>
      </div>
    </div>
  </div>
</body>
</html>
"""


def render_wechat_diagram_html(
    title: str,
    points: Iterable[str] | None = None,
    *,
    subtitle: str = "",
    brand_name: str = "",
    theme: str = "cinematic_poster",
) -> str:
    """Render a 1080x640 horizontal editorial summary diagram (inline SVG, zero external CDN)."""
    theme_name, _ = _resolve_theme(theme)
    ep = _editorial_palette(theme_name)
    safe_title = html.escape((title or "").strip() or "核心脉络图解")
    safe_subtitle = html.escape((subtitle or "").strip())
    safe_brand = html.escape((brand_name or "").strip() or "精选专栏")
    raw_points = [str(p).strip() for p in (points or []) if str(p).strip()]
    nodes = [html.escape(p) for p in raw_points[:4]] or [
        "明确核心痛点与场景切入",
        "拆解可复用的关键步骤",
        "验证效果并沉淀行动清单",
    ]

    arrow_svg = (
        f'<div style="flex:0 0 28px;display:flex;align-items:center;justify-content:center;">'
        f'<svg width="28" height="24" viewBox="0 0 28 24" fill="none">'
        f'<line x1="2" y1="12" x2="22" y2="12" stroke="{ep["accent"]}" stroke-width="1.5" />'
        f'<polyline points="17,7 23,12 17,17" fill="none" stroke="{ep["accent"]}" stroke-width="1.5" '
        f'stroke-linecap="round" stroke-linejoin="round" />'
        f"</svg></div>"
    )
    node_cards = [
        f'<div style="flex:1;min-width:0;padding:20px;background:{ep["surface"]};'
        f'border:1px solid {ep["hairline"]};border-radius:8px;display:flex;flex-direction:column;gap:12px;">'
        f'<div style="display:flex;justify-content:space-between;align-items:center;'
        f'padding-bottom:10px;border-bottom:1px solid {ep["hairline"]};">'
        f'<span style="font-family:{MONO_FONT_STACK};font-size:18px;font-weight:700;'
        f'color:{ep["accent"]};">{idx:02d}</span>'
        f'<svg width="12" height="12" viewBox="0 0 12 12" fill="none">'
        f'<circle cx="6" cy="6" r="4" stroke="{ep["accent"]}" stroke-width="1.2" /></svg>'
        f"</div>"
        f'<div style="font-size:20px;line-height:1.55;color:{ep["ink"]};font-weight:500;'
        f'word-break:break-word;">{pt}</div>'
        f"</div>"
        for idx, pt in enumerate(nodes, start=1)
    ]
    row_html = arrow_svg.join(node_cards)
    subtitle_block = (
        f'<p style="margin:8px 0 0 0;font-size:18px;line-height:1.5;color:{ep["muted"]};">{safe_subtitle}</p>'
        if safe_subtitle
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: {WECHAT_DIAGRAM_WIDTH}px;
      height: {WECHAT_DIAGRAM_HEIGHT}px;
      overflow: hidden;
      font-family: {FONT_STACK};
      background: {ep["canvas"]};
      color: {ep["ink"]};
    }}
  </style>
</head>
<body>
  <div data-diagram-type="wechat_summary"
       style="width:{WECHAT_DIAGRAM_WIDTH}px;height:{WECHAT_DIAGRAM_HEIGHT}px;padding:32px;display:flex;align-items:stretch;">
    <div style="width:100%;height:100%;padding:32px 36px;background:{ep["surface"]};border:1px solid {ep["hairline"]};
                border-radius:10px;display:flex;flex-direction:column;justify-content:space-between;">
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;
                    padding-bottom:14px;border-bottom:1px solid {ep["hairline"]};">
          <span style="font-family:{MONO_FONT_STACK};font-size:16px;font-weight:700;
                       letter-spacing:1.2px;color:{ep["accent"]};">SUMMARY · 核心脉络图解</span>
          <span style="font-size:16px;font-weight:600;color:{ep["muted"]};">{safe_brand}</span>
        </div>
        <h1 style="margin:20px 0 0 0;font-size:32px;line-height:1.3;font-weight:800;color:{ep["ink"]};">
          {safe_title}
        </h1>
        {subtitle_block}
      </div>
      <div style="display:flex;align-items:stretch;gap:4px;margin:20px 0;">
        {row_html}
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;
                  padding-top:12px;border-top:1px solid {ep["hairline"]};
                  font-size:15px;color:{ep["muted"]};">
        <span>{safe_brand} · 一图看懂核心步骤</span>
        <span style="font-family:{MONO_FONT_STACK};color:{ep["accent"]};">{len(nodes):02d} NODES</span>
      </div>
    </div>
  </div>
</body>
</html>
"""


def render_card_html(
    card_type: str,
    title: str,
    subtitle: str = "",
    points: Iterable[str] | None = None,
    *,
    brand_name: str = "",
    page_index: int = 1,
    total_pages: int = 1,
    theme: str = "cinematic_poster",
    visual_uri: str | None = None,
    logo_uri: str | None = None,
    badge_text: str | None = None,
    diagram_type: str | None = None,
) -> str:
    """Render a self-contained 1080x1440 (3:4) HTML card (cover poster or editorial infographic)."""
    theme_name, palette = _resolve_theme(theme)
    safe_title = html.escape(title.strip())
    safe_subtitle = html.escape(subtitle.strip())
    safe_brand = html.escape(brand_name.strip() or "精选笔记")
    safe_badge = html.escape((badge_text or "").strip())
    raw_points = [str(p).strip() for p in (points or []) if str(p).strip()]
    clean_points = [html.escape(p) for p in raw_points]
    total = max(1, total_pages)
    page_label = f"{page_index:02d} / {total:02d}"
    progress_pct = int(round((page_index / total) * 100))

    if card_type != "cover":
        req_dtype = (diagram_type or "").strip().lower()
        resolved_dtype = (
            req_dtype
            if req_dtype in EDITORIAL_DIAGRAM_TYPES
            else infer_diagram_type(title, raw_points, page_index=page_index)
        )
        return _render_editorial_inner_card(
            resolved_dtype,
            safe_title=safe_title,
            safe_subtitle=safe_subtitle,
            raw_points=raw_points,
            safe_brand=safe_brand,
            page_label=page_label,
            progress_pct=progress_pct,
            theme_name=theme_name,
            logo_uri=logo_uri,
            safe_badge=safe_badge,
        )

    logo_img = (
        f'<img src="{logo_uri}" alt="logo" style="width:46px;height:46px;border-radius:12px;'
        f'object-fit:cover;border:1px solid {palette["border"]};margin-right:12px;" />'
        if logo_uri
        else ""
    )
    badge_pill = (
        f'<span style="display:inline-block;padding:10px 26px;border-radius:999px;'
        f'background:{palette["badge_bg"]};color:{palette["badge_fg"]};'
        f'border:1px solid {palette["badge_border"]};font-size:26px;font-weight:700;'
        f'letter-spacing:1.5px;">{safe_badge}</span>'
        if safe_badge
        else ""
    )

    # Full-bleed cinematic poster cover when theme == cinematic_poster and visual_uri is available
    if card_type == "cover" and theme_name == "cinematic_poster" and visual_uri:
        t_len = len(title.strip())
        title_size = 108 if t_len <= 10 else (96 if t_len <= 16 else 84)
        subtitle_html = (
            f'<p style="margin:26px 0 0 0;font-size:40px;line-height:1.42;font-weight:700;'
            f'color:#ffd166;text-shadow:0 4px 18px rgba(0,0,0,0.68);">'
            f"{safe_subtitle}</p>"
            if safe_subtitle
            else ""
        )
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: {CARD_WIDTH}px;
      height: {CARD_HEIGHT}px;
      overflow: hidden;
      font-family: {FONT_STACK};
      background: #0a101c;
    }}
  </style>
</head>
<body>
  <div style="position:relative;width:{CARD_WIDTH}px;height:{CARD_HEIGHT}px;overflow:hidden;">
    <img src="{visual_uri}" alt="poster"
         style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block;" />
    <div style="position:absolute;inset:0;
                background:linear-gradient(180deg, rgba(10,16,28,0.84) 0%, rgba(10,16,28,0.34) 42%, rgba(10,16,28,0) 64%);"></div>
    <div style="position:absolute;inset:0;
                background:linear-gradient(0deg, rgba(10,16,28,0.68) 0%, rgba(10,16,28,0) 24%);"></div>
    <div style="position:relative;z-index:2;width:100%;height:100%;padding:64px 68px 54px 68px;
                display:flex;flex-direction:column;justify-content:space-between;">
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:34px;">
          <div style="display:flex;align-items:center;">
            {logo_img}
            <span style="font-size:26px;font-weight:700;color:#ffffff;letter-spacing:1px;
                         text-shadow:0 2px 12px rgba(0,0,0,0.55);">{safe_brand}</span>
          </div>
          {badge_pill}
        </div>
        <h1 style="margin:0;font-size:{title_size}px;line-height:1.16;font-weight:900;
                   color:#ffffff;letter-spacing:-0.8px;
                   text-shadow:0 6px 24px rgba(0,0,0,0.65);">
          {safe_title}
        </h1>
        {subtitle_html}
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;
                  padding-top:20px;border-top:1px solid rgba(255,255,255,0.22);
                  font-size:24px;color:rgba(255,255,255,0.86);">
        <span style="font-weight:600;letter-spacing:1px;">{safe_brand}</span>
        <span style="font-weight:700;color:{palette['accent']};">{page_label}</span>
      </div>
    </div>
  </div>
</body>
</html>
"""

    surface_bg = palette["surface"]
    surface_border = palette["border"]
    shadow = palette["shadow"]

    if card_type == "cover":
        title_size = 58 if visual_uri else 70
        max_points = 3 if visual_uri else 4
        visual_block = (
            f'<div style="margin:28px 0 24px 0;height:450px;border-radius:26px;overflow:hidden;'
            f'border:2px solid {surface_border};box-shadow:0 18px 40px rgba(0,0,0,0.12);">'
            f'<img src="{visual_uri}" alt="cover-visual" '
            f'style="width:100%;height:100%;object-fit:cover;display:block;" />'
            f"</div>"
            if visual_uri
            else f'<div style="width:110px;height:8px;border-radius:999px;margin:34px 0 28px 0;'
            f'background:{palette["accent"]};"></div>'
        )
        pill_items = "".join(
            f'<li style="margin:0 0 14px 0;padding:16px 22px;border-radius:16px;'
            f'background:{palette["accent_soft"]};border:1px solid {surface_border};'
            f'font-size:27px;line-height:1.45;color:{palette["ink"]};list-style:none;">'
            f'<span style="color:{palette["accent"]};font-weight:800;margin-right:12px;">0{idx}.</span>'
            f"{item}</li>"
            for idx, item in enumerate(clean_points[:max_points], start=1)
        )
        points_block = (
            f'<ul style="margin:20px 0 0 0;padding:0;">{pill_items}</ul>'
            if pill_items
            else ""
        )
        body_html = f"""
        <div style="display:flex;flex-direction:column;justify-content:space-between;height:100%;">
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:28px;">
              <div style="display:flex;align-items:center;">
                {logo_img}
                <span style="font-size:27px;font-weight:700;color:{palette["ink"]};">{safe_brand}</span>
              </div>
              {badge_pill}
            </div>
            <h1 style="margin:0;font-size:{title_size}px;line-height:1.25;font-weight:800;
                       color:{palette["ink"]};letter-spacing:-0.6px;">
              {safe_title}
            </h1>
            <p style="margin:18px 0 0 0;font-size:30px;line-height:1.55;color:{palette["muted"]};">
              {safe_subtitle}
            </p>
            {visual_block}
            {points_block}
          </div>
          <div style="padding-top:22px;border-top:1px solid {surface_border};">
            <div style="display:flex;justify-content:space-between;align-items:center;
                        font-size:24px;color:{palette["muted"]};margin-bottom:12px;">
              <span style="font-weight:600;color:{palette["ink"]};">{safe_brand}</span>
              <span style="font-weight:700;color:{palette["accent"]};">{page_label}</span>
            </div>
            <div style="width:100%;height:7px;border-radius:999px;background:{palette["accent_soft"]};overflow:hidden;">
              <div style="width:{progress_pct}%;height:100%;border-radius:999px;background:{palette["accent"]};"></div>
            </div>
          </div>
        </div>
        """
    else:
        step_num = max(1, page_index - 1)
        bullet_items = "".join(
            f'<li style="margin:0 0 22px 0;padding:22px 26px;border-radius:20px;'
            f'background:{palette["accent_soft"]};border:1px solid {surface_border};'
            f'border-left:6px solid {palette["accent"]};'
            f'font-size:30px;line-height:1.55;color:{palette["ink"]};list-style:none;">'
            f'<span style="display:inline-block;min-width:46px;font-weight:800;'
            f'color:{palette["accent"]};">{idx:02d}</span>{item}</li>'
            for idx, item in enumerate(clean_points[:5], start=1)
        )
        subtitle_html = (
            f'<p style="margin:14px 0 0 0;font-size:28px;line-height:1.55;'
            f'color:{palette["muted"]};">{safe_subtitle}</p>'
            if safe_subtitle
            else ""
        )
        body_html = f"""
        <div style="display:flex;flex-direction:column;justify-content:space-between;height:100%;">
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <div style="display:flex;align-items:center;">
                <span style="display:inline-flex;align-items:center;justify-content:center;
                             width:64px;height:64px;border-radius:18px;margin-right:16px;
                             background:{palette["badge_bg"]};color:{palette["badge_fg"]};
                             border:1px solid {palette["badge_border"]};
                             font-size:30px;font-weight:800;">
                  {step_num:02d}
                </span>
                {badge_pill}
              </div>
              <span style="font-size:24px;color:{palette["muted"]};font-weight:700;">
                {page_label}
              </span>
            </div>
            <h2 style="margin:30px 0 0 0;font-size:52px;line-height:1.28;font-weight:800;
                       color:{palette["ink"]};">
              {safe_title}
            </h2>
            {subtitle_html}
            <ul style="margin:36px 0 0 0;padding:0;">
              {bullet_items}
            </ul>
          </div>
          <div style="padding-top:22px;border-top:1px solid {surface_border};">
            <div style="display:flex;justify-content:space-between;align-items:center;
                        font-size:24px;color:{palette["muted"]};margin-bottom:14px;">
              <div style="display:flex;align-items:center;">
                {logo_img}
                <span style="font-weight:700;color:{palette["ink"]};">{safe_brand}</span>
              </div>
              <span style="font-weight:600;color:{palette["accent"]};">{page_label}</span>
            </div>
            <div style="width:100%;height:7px;border-radius:999px;background:{palette["accent_soft"]};overflow:hidden;">
              <div style="width:{progress_pct}%;height:100%;border-radius:999px;background:{palette["accent"]};"></div>
            </div>
          </div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: {CARD_WIDTH}px;
      height: {CARD_HEIGHT}px;
      overflow: hidden;
      font-family: {FONT_STACK};
      background: {palette["bg"]};
    }}
  </style>
</head>
<body>
  <div style="width:{CARD_WIDTH}px;height:{CARD_HEIGHT}px;padding:56px;display:flex;
              align-items:stretch;justify-content:center;">
    <div style="width:100%;height:100%;padding:56px;border-radius:36px;
                background:{surface_bg};border:1.5px solid {surface_border};
                box-shadow:{shadow};">
      {body_html}
    </div>
  </div>
</body>
</html>
"""


def render_wechat_cover_html(
    title: str,
    subtitle: str = "",
    brand_name: str = "",
    *,
    theme: str = "cinematic_poster",
    visual_uri: str | None = None,
    logo_uri: str | None = None,
    badge_text: str | None = None,
) -> str:
    """Render a 900x383 (2.35:1) WeChat OA cover HTML (full-bleed cinematic poster or clean editorial)."""
    theme_name, palette = _resolve_theme(theme)
    safe_title = html.escape(title.strip())
    safe_subtitle = html.escape(subtitle.strip())
    safe_brand = html.escape(brand_name.strip() or "精选专栏")
    safe_badge = html.escape((badge_text or "").strip())
    pill_text = f"{safe_badge} · {safe_brand}" if safe_badge else safe_brand

    logo_img = (
        f'<img src="{logo_uri}" alt="logo" style="width:28px;height:28px;border-radius:8px;'
        f'object-fit:cover;margin-right:8px;" />'
        if logo_uri
        else ""
    )

    # Full-bleed horizontal cinematic poster when cinematic_poster + visual_uri
    if theme_name == "cinematic_poster" and visual_uri:
        title_size = 32 if len(title.strip()) > 20 else 38
        subtitle_block = (
            f'<p style="margin:12px 0 0 0;font-size:17px;line-height:1.5;color:{palette["accent"]};'
            f'max-width:480px;overflow:hidden;text-overflow:ellipsis;display:-webkit-box;'
            f'-webkit-line-clamp:2;-webkit-box-orient:vertical;'
            f'text-shadow:0 2px 12px rgba(0,0,0,0.6);">{safe_subtitle}</p>'
            if safe_subtitle
            else ""
        )
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: {WECHAT_COVER_WIDTH}px;
      height: {WECHAT_COVER_HEIGHT}px;
      overflow: hidden;
      font-family: {FONT_STACK};
      background: #0a101c;
    }}
  </style>
</head>
<body>
  <div style="position:relative;width:{WECHAT_COVER_WIDTH}px;height:{WECHAT_COVER_HEIGHT}px;overflow:hidden;">
    <img src="{visual_uri}" alt="wechat-poster"
         style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block;" />
    <div style="position:absolute;inset:0;
                background:linear-gradient(90deg, rgba(10,16,28,0.85) 0%, rgba(10,16,28,0.52) 52%, rgba(10,16,28,0.08) 100%);"></div>
    <div style="position:relative;z-index:2;width:100%;height:100%;padding:34px 42px;
                display:flex;flex-direction:column;justify-content:center;align-items:flex-start;">
      <div style="display:inline-flex;align-items:center;padding:6px 16px;border-radius:999px;
                  background:{palette['badge_bg']};color:{palette['badge_fg']};
                  border:1px solid {palette['badge_border']};font-size:14px;font-weight:700;
                  letter-spacing:1px;margin-bottom:16px;">
        {logo_img}<span>{pill_text}</span>
      </div>
      <h1 style="margin:0;font-size:{title_size}px;line-height:1.28;font-weight:900;
                 color:#ffffff;max-width:510px;word-break:break-word;
                 text-shadow:0 4px 20px rgba(0,0,0,0.65);">
        {safe_title}
      </h1>
      {subtitle_block}
    </div>
  </div>
</body>
</html>
"""

    if visual_uri:
        title_size = 29 if len(title.strip()) > 20 else 35
        subtitle_block = (
            f'<p style="margin:12px 0 0 0;font-size:16px;line-height:1.5;color:{palette["muted"]};'
            f'overflow:hidden;text-overflow:ellipsis;display:-webkit-box;'
            f'-webkit-line-clamp:2;-webkit-box-orient:vertical;">{safe_subtitle}</p>'
            if safe_subtitle
            else ""
        )
        inner_html = f"""
        <div style="width:100%;height:100%;padding:24px 30px;border-radius:22px;
                    background:{palette["surface"]};border:1.5px solid {palette["border"]};
                    box-shadow:{palette["shadow"]};
                    display:flex;align-items:center;justify-content:space-between;gap:24px;">
          <div style="flex:0 0 56%;display:flex;flex-direction:column;justify-content:center;text-align:left;">
            <div style="display:inline-flex;align-items:center;align-self:flex-start;
                        padding:6px 16px;border-radius:999px;background:{palette["badge_bg"]};
                        color:{palette["badge_fg"]};font-size:14px;font-weight:700;
                        letter-spacing:1px;margin-bottom:14px;">
              {logo_img}<span>{pill_text}</span>
            </div>
            <h1 style="margin:0;font-size:{title_size}px;line-height:1.28;font-weight:800;
                       color:{palette["ink"]};word-break:break-word;">
              {safe_title}
            </h1>
            <div style="width:64px;height:4px;border-radius:999px;margin-top:14px;
                        background:{palette["accent"]};"></div>
            {subtitle_block}
          </div>
          <div style="flex:1;height:100%;display:flex;align-items:center;justify-content:center;">
            <div style="width:100%;height:268px;border-radius:18px;overflow:hidden;
                        border:1.5px solid {palette["border"]};">
              <img src="{visual_uri}" alt="wechat-visual"
                   style="width:100%;height:100%;object-fit:cover;display:block;" />
            </div>
          </div>
        </div>
        """
    else:
        title_size = 32 if len(title.strip()) > 22 else 40
        subtitle_block = (
            f'<p style="margin:14px 0 0 0;font-size:18px;line-height:1.5;color:{palette["muted"]};'
            f'max-width:740px;overflow:hidden;text-overflow:ellipsis;display:-webkit-box;'
            f'-webkit-line-clamp:2;-webkit-box-orient:vertical;">{safe_subtitle}</p>'
            if safe_subtitle
            else ""
        )
        inner_html = f"""
        <div style="width:100%;height:100%;padding:28px 42px;border-radius:22px;
                    background:{palette["surface"]};border:1.5px solid {palette["border"]};
                    box-shadow:{palette["shadow"]};
                    display:flex;flex-direction:column;align-items:center;justify-content:center;
                    text-align:center;">
          <div style="display:inline-flex;align-items:center;padding:6px 18px;border-radius:999px;
                      background:{palette["badge_bg"]};color:{palette["badge_fg"]};
                      border:1px solid {palette["badge_border"]};
                      font-size:14px;font-weight:700;letter-spacing:1.2px;margin-bottom:14px;">
            {logo_img}<span>{pill_text}</span>
          </div>
          <h1 style="margin:0;font-size:{title_size}px;line-height:1.3;font-weight:800;
                     color:{palette["ink"]};max-width:760px;word-break:break-word;">
            {safe_title}
          </h1>
          <div style="width:72px;height:4px;border-radius:999px;margin-top:16px;
                      background:{palette["accent"]};"></div>
          {subtitle_block}
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: {WECHAT_COVER_WIDTH}px;
      height: {WECHAT_COVER_HEIGHT}px;
      overflow: hidden;
      font-family: {FONT_STACK};
      background: {palette["bg"]};
    }}
  </style>
</head>
<body>
  <div style="width:{WECHAT_COVER_WIDTH}px;height:{WECHAT_COVER_HEIGHT}px;padding:24px 30px;
              display:flex;align-items:center;justify-content:center;">
    {inner_html}
  </div>
</body>
</html>
"""


_CJK_VISUAL_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]+"
)


def strip_cjk_for_english_visual(text: str, fallback: str = "") -> str:
    """Remove CJK/fullwidth characters from visual overlays destined for English overseas platforms."""
    raw = str(text or "")
    cleaned = _CJK_VISUAL_RE.sub(" ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|:/·•—–,;")
    return cleaned if cleaned else str(fallback or "")


def render_overseas_cover_html(
    title: str,
    subtitle: str = "",
    *,
    platform: str = "x",
    brand_name: str = "",
    visual_uri: str | None = None,
    badge_text: str | None = None,
    tags: Iterable[str] | None = None,
    lang: str = "en",
) -> tuple[str, int, int]:
    """Render pure-English (zero Chinese when lang='en') social cover HTML for overseas platforms."""
    plat = str(platform or "x").strip().lower()
    is_portrait = plat in OVERSEAS_PORTRAIT_PLATFORMS
    width = OVERSEAS_PORTRAIT_WIDTH if is_portrait else OVERSEAS_LANDSCAPE_WIDTH
    height = OVERSEAS_PORTRAIT_HEIGHT if is_portrait else OVERSEAS_LANDSCAPE_HEIGHT
    is_en = str(lang or "en").strip().lower() != "zh"

    badge_defaults = {
        "x": "TECH FLASH",
        "facebook": "GLOBAL INSIGHT",
        "linkedin": "EXECUTIVE BRIEF",
        "threads": "QUICK TAKE",
        "instagram": "VISUAL STORY",
        "tiktok": "WATCH THIS",
    }
    raw_badge = str(badge_text or "").strip()
    raw_brand = str(brand_name or "").strip()
    raw_title = str(title or "").strip()
    raw_sub = str(subtitle or "").strip()

    if is_en:
        clean_title = strip_cjk_for_english_visual(raw_title, fallback="Global Tech Insight")
        clean_sub = strip_cjk_for_english_visual(raw_sub, fallback="")
        clean_badge = strip_cjk_for_english_visual(raw_badge, fallback=badge_defaults.get(plat, "GLOBAL INSIGHT"))
        clean_brand = strip_cjk_for_english_visual(raw_brand, fallback="GLOBAL TECH PULSE")
        clean_tags = [
            "#" + strip_cjk_for_english_visual(str(t).lstrip("#")).replace(" ", "")
            for t in (tags or [])
            if strip_cjk_for_english_visual(str(t).lstrip("#"))
        ][:3]
        font_family = OVERSEAS_FONT_STACK
        html_lang = "en"
    else:
        clean_title = raw_title or "前沿观察"
        clean_sub = raw_sub
        clean_badge = raw_badge or badge_defaults.get(plat, "GLOBAL INSIGHT")
        clean_brand = raw_brand or "GLOBAL TECH PULSE"
        clean_tags = [f"#{str(t).lstrip('#').strip()}" for t in (tags or []) if str(t).strip()][:3]
        font_family = FONT_STACK
        html_lang = "zh-CN"

    if len(clean_title) > 105:
        clean_title = clean_title[:102].rsplit(" ", 1)[0].rstrip(" ,;:-—") + "..."
    if len(clean_sub) > 150:
        clean_sub = clean_sub[:147].rsplit(" ", 1)[0].rstrip(" ,;:-—") + "..."

    safe_title = html.escape(clean_title)
    safe_sub = html.escape(clean_sub)
    safe_badge = html.escape(clean_badge.upper() if is_en else clean_badge)
    safe_brand = html.escape(clean_brand)

    tlen = len(clean_title)
    if is_portrait:
        title_size = 76 if tlen <= 34 else (64 if tlen <= 58 else (54 if tlen <= 82 else 46))
    else:
        title_size = 56 if tlen <= 38 else (48 if tlen <= 64 else (40 if tlen <= 86 else 35))

    accent_grad = (
        "linear-gradient(90deg, #f59e0b 0%, #fbbf24 100%)"
        if plat == "linkedin"
        else "linear-gradient(90deg, #38bdf8 0%, #34d399 100%)"
    )
    bg_layer = (
        f'<img src="{visual_uri}" alt="" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;" />'
        if visual_uri
        else '<div style="position:absolute;inset:0;background:radial-gradient(circle at 22% 18%, #1e3a5f 0%, #0b1220 75%);"></div>'
    )
    tags_html = "".join(
        f'<span style="display:inline-block;padding:6px 14px;border-radius:999px;'
        f'background:rgba(255,255,255,0.12);border:1px solid rgba(255,255,255,0.22);'
        f'color:#e2e8f0;font-size:{22 if is_portrait else 17}px;font-weight:600;">{html.escape(t)}</span>'
        for t in clean_tags
    )
    sub_block = (
        f'<p style="margin:{22 if is_portrait else 14}px 0 0 0;font-size:{28 if is_portrait else 21}px;'
        f'line-height:1.48;color:#cbd5e1;font-weight:500;">{safe_sub}</p>'
        if safe_sub
        else ""
    )

    if is_portrait:
        scrim = (
            "linear-gradient(180deg, rgba(8,12,22,0.55) 0%, rgba(8,12,22,0.18) 38%, "
            "rgba(8,12,22,0.82) 72%, rgba(8,12,22,0.95) 100%)"
        )
        card_html = f"""
        <div style="position:relative;z-index:2;width:100%;height:100%;padding:64px 60px;
                    display:flex;flex-direction:column;justify-content:space-between;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;">
            <span style="display:inline-flex;align-items:center;padding:10px 22px;border-radius:999px;
                         background:rgba(15,23,42,0.72);border:1px solid rgba(56,189,248,0.48);
                         color:#7dd3fc;font-size:22px;font-weight:800;letter-spacing:2.4px;">{safe_badge}</span>
            <span style="color:rgba(241,245,249,0.88);font-size:22px;font-weight:700;letter-spacing:1.2px;">{safe_brand}</span>
          </div>
          <div style="padding:44px 46px;border-radius:30px;background:rgba(15,23,42,0.76);
                      border:1.5px solid rgba(255,255,255,0.20);box-shadow:0 28px 64px rgba(0,0,0,0.45);">
            <div style="width:92px;height:7px;border-radius:999px;background:{accent_grad};margin-bottom:24px;"></div>
            <h1 style="margin:0;font-size:{title_size}px;line-height:1.15;font-weight:900;color:#ffffff;
                       letter-spacing:-0.02em;word-break:break-word;">{safe_title}</h1>
            {sub_block}
            <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:26px;">{tags_html}</div>
          </div>
        </div>
        """
    else:
        scrim = (
            "linear-gradient(100deg, rgba(8,12,22,0.92) 0%, rgba(8,12,22,0.78) 54%, rgba(8,12,22,0.28) 100%)"
        )
        card_html = f"""
        <div style="position:relative;z-index:2;width:100%;height:100%;padding:54px 62px;
                    display:flex;flex-direction:column;justify-content:space-between;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;">
            <span style="display:inline-flex;align-items:center;padding:7px 18px;border-radius:999px;
                         background:rgba(56,189,248,0.18);border:1px solid rgba(56,189,248,0.45);
                         color:#7dd3fc;font-size:16px;font-weight:800;letter-spacing:2px;">{safe_badge}</span>
            <span style="color:rgba(241,245,249,0.85);font-size:16px;font-weight:700;letter-spacing:1.2px;">{safe_brand}</span>
          </div>
          <div style="max-width:860px;padding-left:24px;border-left:6px solid #38bdf8;">
            <h1 style="margin:0;font-size:{title_size}px;line-height:1.15;font-weight:900;color:#ffffff;
                       letter-spacing:-0.02em;text-shadow:0 6px 24px rgba(0,0,0,0.45);word-break:break-word;">{safe_title}</h1>
            {sub_block}
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;">
            <div style="display:flex;gap:8px;flex-wrap:wrap;">{tags_html}</div>
            <div style="width:120px;height:5px;border-radius:999px;background:{accent_grad};"></div>
          </div>
        </div>
        """

    html_doc = f"""<!DOCTYPE html>
<html lang="{html_lang}">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width={width}, height={height}, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0; width: {width}px; height: {height}px;
      overflow: hidden; font-family: {font_family}; background: #0b1220;
    }}
  </style>
</head>
<body>
  <div style="position:relative;width:{width}px;height:{height}px;overflow:hidden;">
    {bg_layer}
    <div style="position:absolute;inset:0;z-index:1;background:{scrim};"></div>
    {card_html}
  </div>
</body>
</html>
"""
    return html_doc, width, height


def find_headless_browser() -> str | None:
    """Locate an installed Chromium/Edge/Chrome executable for headless screenshots."""
    for name in ("msedge", "chrome", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found

    if os.name == "nt":
        candidates = (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        )
        for path in candidates:
            if Path(path).is_file():
                return path
    elif sys.platform == "darwin":
        mac_candidates = (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        )
        for path in mac_candidates:
            if Path(path).is_file():
                return path
    return None


def render_html_to_png(
    html_path: Path | str,
    png_path: Path | str,
    width: int = CARD_WIDTH,
    height: int = CARD_HEIGHT,
    *,
    render_png: bool = True,
    timeout: int = 30,
) -> dict[str, object]:
    """Optionally screenshot an HTML card/cover to PNG using a local headless browser."""
    if not render_png:
        return {"png_rendered": False, "png_path": None, "reason": "disabled_by_flag"}

    browser = find_headless_browser()
    if not browser:
        return {"png_rendered": False, "png_path": None, "reason": "no_headless_browser"}

    src = Path(html_path).resolve()
    dst = Path(png_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        browser,
        "--headless",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--window-size={width},{height}",
        f"--screenshot={dst}",
        src.as_uri(),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"png_rendered": False, "png_path": None, "reason": f"browser_error: {exc}"}

    if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
        return {"png_rendered": True, "png_path": str(dst), "reason": "ok"}

    return {
        "png_rendered": False,
        "png_path": None,
        "reason": f"screenshot_failed_rc_{proc.returncode}",
    }


def render_html_batch_to_png(
    jobs: list[dict[str, object]],
    *,
    render_png: bool = True,
    timeout: int = 30,
    max_workers: int = 4,
) -> list[dict[str, object]]:
    """Render a batch of HTML cards/covers to PNG reusing one headless browser (fallback: parallel CLI)."""
    if not jobs:
        return []
    if not render_png:
        return [
            {"png_rendered": False, "png_path": None, "reason": "disabled_by_flag"}
            for _ in jobs
        ]

    browser_path = find_headless_browser()
    if not browser_path:
        return [
            {"png_rendered": False, "png_path": None, "reason": "no_headless_browser"}
            for _ in jobs
        ]

    results: list[dict[str, object] | None] = [None] * len(jobs)

    # Fast path: single Playwright headless browser instance (~0.15s/card vs ~5s cold launch per card)
    try:
        from playwright.sync_api import sync_playwright  # type: ignore

        with sync_playwright() as pw:
            launch_kwargs: dict[str, object] = {
                "headless": True,
                "executable_path": browser_path,
                "args": ["--disable-gpu", "--hide-scrollbars"],
            }
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                page = browser.new_page(viewport={"width": CARD_WIDTH, "height": CARD_HEIGHT})
                cur_size = (CARD_WIDTH, CARD_HEIGHT)
                for idx, job in enumerate(jobs):
                    try:
                        src = Path(str(job["html_path"])).resolve()
                        dst = Path(str(job["png_path"])).resolve()
                        w = int(job.get("width") or CARD_WIDTH)
                        h = int(job.get("height") or CARD_HEIGHT)
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if (w, h) != cur_size:
                            page.set_viewport_size({"width": w, "height": h})
                            cur_size = (w, h)
                        page.goto(src.as_uri(), wait_until="load", timeout=max(5, int(timeout)) * 1000)
                        page.screenshot(path=str(dst), full_page=False, timeout=max(5, int(timeout)) * 1000)
                        if dst.is_file() and dst.stat().st_size > 0:
                            results[idx] = {"png_rendered": True, "png_path": str(dst), "reason": "ok"}
                    except Exception:
                        results[idx] = None
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception:
        pass

    # Fallback for any failed/unrendered jobs: parallel headless CLI screenshots
    pending = [i for i, r in enumerate(results) if r is None]
    if pending:
        workers = max(1, min(int(max_workers), len(pending)))

        def _run_one(i: int) -> tuple[int, dict[str, object]]:
            job = jobs[i]
            return i, render_html_to_png(
                str(job["html_path"]),
                str(job["png_path"]),
                width=int(job.get("width") or CARD_WIDTH),
                height=int(job.get("height") or CARD_HEIGHT),
                render_png=True,
                timeout=timeout,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for i, res in pool.map(_run_one, pending):
                results[i] = res

    return [
        r if isinstance(r, dict) else {"png_rendered": False, "png_path": None, "reason": "batch_failed"}
        for r in results
    ]


def _format_inline_md(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(
        r"\*\*(.+?)\*\*",
        r'<strong style="color:#b45309;font-weight:700;">\1</strong>',
        escaped,
    )
    escaped = re.sub(
        r"`([^`]+)`",
        r'<code style="padding:2px 6px;border-radius:4px;background:#f3f4f6;'
        r'color:#c7254e;font-size:14px;">\1</code>',
        escaped,
    )
    return escaped


def markdown_to_wechat_html(
    md_text: str,
    *,
    title: str = "",
    brand_name: str = "",
    strip_h1: bool | None = None,
) -> str:
    """Convert Markdown article to magazine-style WeChat OA inline-CSS HTML (zero external CDN)."""
    lines = md_text.replace("\r\n", "\n").splitlines()
    blocks: list[str] = []
    list_type: str | None = None
    list_items: list[str] = []
    quote_lines: list[str] = []
    should_strip_h1 = bool(title.strip()) if strip_h1 is None else bool(strip_h1)

    def flush_list() -> None:
        nonlocal list_type, list_items
        if list_type and list_items:
            tag = list_type
            items_html = "".join(
                f'<li style="margin:8px 0;line-height:1.85;color:#2b2f36;font-size:16px;'
                f'letter-spacing:0.04em;">{it}</li>'
                for it in list_items
            )
            blocks.append(
                f'<{tag} style="margin:14px 0 22px 0;padding-left:22px;">{items_html}</{tag}>'
            )
        list_type = None
        list_items = []

    def flush_quote() -> None:
        nonlocal quote_lines
        if quote_lines:
            joined = "<br/>".join(_format_inline_md(q) for q in quote_lines)
            blocks.append(
                '<blockquote style="margin:20px 0;background:#f8f6f2;border-left:3px solid #d4943a;'
                'padding:14px 18px;border-radius:8px;color:#4b5563;font-size:15px;'
                f'font-style:italic;line-height:1.85;letter-spacing:0.04em;">{joined}</blockquote>'
            )
        quote_lines = []

    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            flush_list()
            flush_quote()
            continue

        if re.fullmatch(r"(-{3,}|\*{3,})", stripped):
            flush_list()
            flush_quote()
            blocks.append(
                '<hr style="border:none;border-top:1px solid #eadfce;margin:26px 0;" />'
            )
            continue

        if stripped.startswith("> "):
            flush_list()
            quote_lines.append(stripped[2:].strip())
            continue
        flush_quote()

        heading_match = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if heading_match:
            flush_list()
            level = len(heading_match.group(1))
            content = _format_inline_md(heading_match.group(2).strip())
            if level == 1:
                if should_strip_h1:
                    continue
                blocks.append(
                    f'<h1 style="margin:0 0 20px 0;font-size:23px;line-height:1.45;'
                    f'font-weight:700;color:#1f242b;letter-spacing:0.03em;">{content}</h1>'
                )
            elif level == 2:
                blocks.append(
                    f'<h2 style="margin:30px 0 14px 0;border-left:4px solid #d4943a;'
                    f'background:#faf6f0;padding:10px 14px;border-radius:6px;'
                    f'font-size:18px;line-height:1.5;font-weight:700;color:#1f242b;">{content}</h2>'
                )
            else:
                blocks.append(
                    f'<h3 style="margin:22px 0 10px 0;font-size:17px;line-height:1.55;'
                    f'font-weight:700;color:#1f242b;">{content}</h3>'
                )
            continue

        ul_match = re.match(r"^[-*]\s+(.+)$", stripped)
        if ul_match:
            if list_type != "ul":
                flush_list()
                list_type = "ul"
            list_items.append(_format_inline_md(ul_match.group(1).strip()))
            continue

        ol_match = re.match(r"^\d+\.\s+(.+)$", stripped)
        if ol_match:
            if list_type != "ol":
                flush_list()
                list_type = "ol"
            list_items.append(_format_inline_md(ol_match.group(1).strip()))
            continue

        flush_list()
        blocks.append(
            f'<p style="margin:0 0 20px 0;font-size:16px;line-height:1.9;'
            f'color:#2b2f36;letter-spacing:0.05em;">{_format_inline_md(stripped)}</p>'
        )

    flush_list()
    flush_quote()

    title_header = (
        f'<h1 style="margin:0 0 22px 0;font-size:23px;line-height:1.45;'
        f'font-weight:700;color:#1f242b;letter-spacing:0.03em;">{html.escape(title.strip())}</h1>'
        if (not should_strip_h1) and title.strip() and not any(b.startswith("<h1 ") for b in blocks)
        else ""
    )

    safe_brand = html.escape(brand_name.strip()) if brand_name.strip() else "我们"
    footer_cta = (
        '<section style="margin:28px 0 6px 0;padding:14px 18px;border-radius:10px;'
        'background:#faf6f0;border:1px solid #efe3cf;color:#5c5346;font-size:14px;'
        'line-height:1.75;letter-spacing:0.04em;text-align:center;">'
        f'✨ 如果这篇分享对你有启发，欢迎点个「在看」或在留言区和 {safe_brand} 聊聊你的看法。'
        "</section>"
    )

    body_content = "\n".join(blocks)
    return (
        f'<section style="max-width:680px;margin:0 auto;padding:12px 6px;color:#2b2f36;'
        f'font-size:16px;line-height:1.9;letter-spacing:0.05em;font-family:{WECHAT_FONT_STACK};'
        f'background:#ffffff;">\n'
        f"{title_header}\n{body_content}\n{footer_cta}\n</section>\n"
    )
