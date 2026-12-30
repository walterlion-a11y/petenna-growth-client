#!/usr/bin/env python3
"""Weekly 3:3:2:2 topic planner engine (pure Python 3 stdlib, zero third-party pip deps).

Blends 4 content buckets:
  - competitor (3): benchmark viral post re-creation
  - hot_trend  (3): niche-filtered public hot trends (read-only RSS/JSON)
  - comment_faq(2): real comment-section questions & objections
  - product_slice(2): focused micro-scenario product feature slices

Outputs a weekly_topics.json 100% compatible with scripts/generate_daily_drafts.py --topics
plus a human-readable weekly_plan.md table in the same directory.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


BUCKET_ORDER = ("competitor", "hot_trend", "comment_faq", "product_slice")
BUCKET_WEIGHTS = {
    "competitor": 3,
    "hot_trend": 3,
    "comment_faq": 2,
    "product_slice": 2,
}
BUCKET_LABELS = {
    "competitor": "同行爆款二创",
    "hot_trend": "垂类热点借势",
    "comment_faq": "评论痛点反哺",
    "product_slice": "产品功能切片",
}

DEFAULT_MOCK_HOT_TRENDS = [
    {"title": "打工人下班后的极简桌面整理术，如何用 10 分钟找回松弛感", "source": "mock_hot"},
    {"title": "租房自习书桌改造实录：治愈系办公角落怎么布置不踩坑", "source": "mock_hot"},
    {"title": "加班到深夜如何保持专注与好心情？这些轻量效率习惯很管用", "source": "mock_hot"},
    {"title": "周末在家办公与萌宠相伴：提升居家学习效率的 3 个小技巧", "source": "mock_hot"},
]


def allocate_buckets(days: int) -> dict[str, int]:
    """Allocate `days` topics across 4 buckets following 3:3:2:2 weights."""
    if days < 1:
        raise ValueError(f"days must be >= 1, got {days}")

    total_weight = sum(BUCKET_WEIGHTS.values())
    exact = {b: (days * BUCKET_WEIGHTS[b]) / total_weight for b in BUCKET_ORDER}
    counts = {b: int(exact[b]) for b in BUCKET_ORDER}
    remainder = days - sum(counts.values())

    # Distribute remaining slots by largest fractional remainder (tie-break by BUCKET_ORDER)
    order_by_rem = sorted(
        BUCKET_ORDER,
        key=lambda b: (-(exact[b] - counts[b]), BUCKET_ORDER.index(b)),
    )
    for idx in range(remainder):
        counts[order_by_rem[idx % len(order_by_rem)]] += 1

    # When days >= 4, guarantee all 4 buckets receive at least 1 slot
    if days >= len(BUCKET_ORDER):
        for b in BUCKET_ORDER:
            if counts[b] == 0:
                donor = max(BUCKET_ORDER, key=lambda k: counts[k])
                if counts[donor] > 1:
                    counts[donor] -= 1
                    counts[b] += 1

    return counts


def filter_hot_items(
    items: list[dict[str, str]],
    keywords: list[str],
    limit: int = 8,
) -> list[dict[str, str]]:
    """Keep items matching niche keywords (case-insensitive) and deduplicate by title."""
    norm_keywords = [k.strip().lower() for k in keywords if str(k).strip()]
    seen_titles: set[str] = set()
    matched: list[dict[str, str]] = []

    for item in items:
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        title_key = title.lower()
        if title_key in seen_titles:
            continue
        haystack = f"{title} {item.get('summary', '')}".lower()
        if norm_keywords and not any(kw in haystack for kw in norm_keywords):
            continue
        seen_titles.add(title_key)
        matched.append(
            {
                "title": title,
                "source": str(item.get("source", "public_feed")).strip(),
                "url": str(item.get("url", "")).strip(),
            }
        )
        if len(matched) >= limit:
            break
    return matched


def _parse_rss_or_atom(raw_xml: bytes, source_name: str) -> list[dict[str, str]]:
    root = ET.fromstring(raw_xml)
    items: list[dict[str, str]] = []
    # RSS 2.0 <item>
    for elem in root.findall(".//item"):
        title = (elem.findtext("title") or "").strip()
        link = (elem.findtext("link") or "").strip()
        desc = (elem.findtext("description") or "").strip()
        if title:
            items.append({"title": title, "url": link, "summary": desc, "source": source_name})
    # Atom <entry>
    if not items:
        for elem in root.iter():
            if elem.tag.endswith("entry"):
                title = ""
                link = ""
                summary = ""
                for child in elem:
                    if child.tag.endswith("title") and child.text:
                        title = child.text.strip()
                    elif child.tag.endswith("link"):
                        link = child.attrib.get("href", "") or (child.text or "").strip()
                    elif child.tag.endswith("summary") and child.text:
                        summary = child.text.strip()
                if title:
                    items.append({"title": title, "url": link, "summary": summary, "source": source_name})
    return items


def _parse_json_feed(raw_bytes: bytes, source_name: str) -> list[dict[str, str]]:
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    records: list[Any]
    if isinstance(data, list):
        records = data
    elif isinstance(data, dict):
        records = data.get("data") or data.get("items") or data.get("list") or []
    else:
        records = []

    items: list[dict[str, str]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        title = str(rec.get("title") or rec.get("name") or "").strip()
        url = str(rec.get("url") or rec.get("link") or "").strip()
        summary = str(rec.get("content") or rec.get("summary") or rec.get("desc") or "").strip()
        if title:
            items.append({"title": title, "url": url, "summary": summary, "source": source_name})
    return items


def fetch_public_hot_trends(
    feeds: list[dict[str, Any]],
    keywords: list[str],
    timeout_s: int = 8,
    limit: int = 8,
) -> list[dict[str, str]]:
    """Fetch read-only public RSS/Atom/JSON feeds and filter by niche keywords. Never crashes on feed errors."""
    collected: list[dict[str, str]] = []
    headers = {"User-Agent": "social-growth-topic-planner/1.0 (+read-only)"}

    for feed in feeds or []:
        url = str(feed.get("url", "")).strip()
        if not url:
            continue
        feed_type = str(feed.get("type", "rss")).strip().lower()
        name = str(feed.get("name") or url).strip()
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
            if feed_type == "json":
                collected.extend(_parse_json_feed(raw, name))
            else:
                collected.extend(_parse_rss_or_atom(raw, name))
        except (urllib.error.URLError, OSError, ET.ParseError, ValueError, KeyError):
            continue

    return filter_hot_items(collected, keywords=keywords, limit=limit)


def build_weekly_prompts(
    sources_data: dict[str, Any],
    bucket_plan: dict[str, int],
    hot_items: list[dict[str, str]],
    days: int,
) -> tuple[str, str]:
    brand = sources_data.get("brand") or {}
    persona = brand.get("persona") or {}
    persona_desc = f"{persona.get('identity', '真实创作者')}；语气：{persona.get('tone', '真诚口语，拒绝硬广官腔')}"
    bucket_summary = ", ".join(
        f"{b}({BUCKET_LABELS[b]}): {bucket_plan[b]}条" for b in BUCKET_ORDER
    )

    system_prompt = (
        "你是小红书/抖音/公众号多平台每周选题主编。请根据给定的产品定位、账号人设、"
        "4 桶配比计划与素材池，一次性输出严格合法的 JSON 对象（不要输出 Markdown 代码块）。\n\n"
        f"必须严格输出 {days} 条差异化、不重复、贴合人设的选题，严格遵守 4 桶数量配比：{bucket_summary}。\n"
        '输出格式：{"topics": [{"id": "week-d01-slug", "title": "吸睛自然选题标题", '
        '"angle": "具体切入角度与生活画面", "cta_hint": "温和评论互动引导", '
        '"bucket": "competitor"|"hot_trend"|"comment_faq"|"product_slice", '
        '"source_ref": "所参考的爆款/热点/提问/功能切片摘要"}]}\n\n'
        "合规约束：严禁出现微信、vx、手机号、加我、二维码、第一、全网最低、100%有效等违禁或极限词；"
        "严禁推销官腔。"
    )

    user_prompt = json.dumps(
        {
            "brand_name": brand.get("name", ""),
            "positioning": brand.get("positioning", ""),
            "target_audience": brand.get("target_audience", ""),
            "persona": persona_desc,
            "selling_points": brand.get("selling_points", []),
            "days": days,
            "bucket_plan": bucket_plan,
            "competitor_refs": sources_data.get("competitor_refs", []),
            "hot_trends": hot_items,
            "comment_faqs": sources_data.get("comment_faqs", []),
            "product_slices": sources_data.get("product_slices", []),
        },
        ensure_ascii=False,
        indent=2,
    )
    return system_prompt, user_prompt


def call_deepseek_weekly(system_prompt: str, user_prompt: str, timeout: int = 60) -> list[dict[str, Any]]:
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key or api_key.startswith("REPLACE_WITH"):
        raise RuntimeError("DEEPSEEK_API_KEY is missing or still a placeholder")

    base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat"
    endpoint = f"{base_url}/chat/completions"

    body = json.dumps(
        {
            "model": model,
            "temperature": 0.7,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        parsed = json.loads(resp.read().decode("utf-8"))
    content = parsed["choices"][0]["message"]["content"]
    result = json.loads(content)
    topics = result.get("topics")
    if not isinstance(topics, list) or not topics:
        raise RuntimeError("DeepSeek returned empty topics list")
    return topics


def build_dry_run_topics(
    sources_data: dict[str, Any],
    bucket_plan: dict[str, int],
    hot_items: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Build deterministic offline weekly topics strictly honoring bucket_plan."""
    competitors = sources_data.get("competitor_refs") or [
        {"title": "下班后 15 分钟整理桌面流", "hook_pattern": "低门槛痛点", "why_it_worked": "共鸣强"}
    ]
    faqs = sources_data.get("comment_faqs") or ["老电脑开着会不会占内存？"]
    slices = sources_data.get("product_slices") or ["一键软暂停与草稿箱同步"]
    hots = hot_items or DEFAULT_MOCK_HOT_TRENDS

    topics: list[dict[str, str]] = []
    day_idx = 1

    # Interleave buckets across days so consecutive days vary in style
    remaining = dict(bucket_plan)
    counters = {b: 0 for b in BUCKET_ORDER}
    while sum(remaining.values()) > 0:
        for bucket in BUCKET_ORDER:
            if remaining[bucket] <= 0:
                continue
            idx = counters[bucket]
            counters[bucket] += 1
            remaining[bucket] -= 1

            if bucket == "competitor":
                ref = competitors[idx % len(competitors)]
                ref_title = str(ref.get("title", "桌面效率分享"))
                topics.append(
                    {
                        "id": f"week-d{day_idx:02d}-competitor-{idx + 1}",
                        "title": f"实测拆解：{ref_title[:16]}（我的省心改版）",
                        "angle": f"借鉴「{ref.get('hook_pattern', '痛点切入')}」结构，结合个人真实办公画面讲清为什么好用",
                        "cta_hint": "你平时最容易卡在哪个环节？评论区聊聊一起优化",
                        "bucket": bucket,
                        "source_ref": ref_title,
                    }
                )
            elif bucket == "hot_trend":
                hot = hots[idx % len(hots)]
                hot_title = str(hot.get("title", "职场效率热点"))
                topics.append(
                    {
                        "id": f"week-d{day_idx:02d}-hot-{idx + 1}",
                        "title": f"借势聊聊：{hot_title[:16]}背后的省力思路",
                        "angle": f"紧扣近期垂类热议话题「{hot_title}」，自然切入日常桌面陪伴与轻量效率方案",
                        "cta_hint": "最近有同感的朋友欢迎在评论区打卡交流",
                        "bucket": bucket,
                        "source_ref": f"{hot.get('source', 'hot')}: {hot_title}",
                    }
                )
            elif bucket == "comment_faq":
                q = str(faqs[idx % len(faqs)])
                topics.append(
                    {
                        "id": f"week-d{day_idx:02d}-faq-{idx + 1}",
                        "title": f"统一回复被问爆的问题：{q[:15]}",
                        "angle": f"直接回应评论区高频疑问「{q}」，用真实录屏/使用细节打消顾虑",
                        "cta_hint": "还有其他想实测的问题欢迎留在评论区，下期继续答疑",
                        "bucket": bucket,
                        "source_ref": q,
                    }
                )
            else:
                sl = str(slices[idx % len(slices)])
                topics.append(
                    {
                        "id": f"week-d{day_idx:02d}-slice-{idx + 1}",
                        "title": f"一个不起眼却超顺手的小细节：{sl[:14]}",
                        "angle": f"聚焦单一微场景「{sl}」，用 3 个生活画面讲透使用前后的直观变化",
                        "cta_hint": "你最常用的是哪个小功能？评论区分享下你的搭配",
                        "bucket": bucket,
                        "source_ref": sl,
                    }
                )
            day_idx += 1
    return topics


def render_weekly_plan_md(
    topics: list[dict[str, Any]],
    bucket_plan: dict[str, int],
    generated_at: str,
    dry_run: bool,
) -> str:
    plan_desc = " / ".join(
        f"{BUCKET_LABELS[b]} {bucket_plan.get(b, 0)}" for b in BUCKET_ORDER
    )
    lines = [
        f"# 下周自动选题日历（{generated_at[:10]}）",
        "",
        f"> 模式：`{'DRY-RUN 离线模拟' if dry_run else 'DeepSeek + 公开热榜实时生成'}` | "
        f"4 桶配比（3:3:2:2）：{plan_desc}",
        "",
        "| 天数 | 所属桶 | 选题 ID | 标题 | 切入角度 | 互动引导 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for idx, t in enumerate(topics, start=1):
        bucket = str(t.get("bucket", ""))
        b_label = BUCKET_LABELS.get(bucket, bucket)
        row = [
            f"Day {idx}",
            b_label,
            str(t.get("id", "")),
            str(t.get("title", "")).replace("|", "｜"),
            str(t.get("angle", "")).replace("|", "｜"),
            str(t.get("cta_hint", "")).replace("|", "｜"),
        ]
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    lines.append("请人工 1 分钟核对后，直接运行 `python scripts/generate_daily_drafts.py --topics <本目录/weekly_topics.json>`。")
    return "\n".join(lines) + "\n"


def send_wecom_weekly_plan(
    out_path: Path,
    topics: list[dict[str, Any]],
    bucket_plan: dict[str, int],
    timeout: int = 10,
) -> bool:
    webhook = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
    if not webhook or webhook.startswith("REPLACE_WITH"):
        return False
    plan_desc = " / ".join(
        f"{BUCKET_LABELS[b]} {bucket_plan.get(b, 0)}" for b in BUCKET_ORDER
    )
    items_md = "\n".join(
        f"> **Day {i}** [{BUCKET_LABELS.get(str(t.get('bucket', '')), '')}] {t.get('title', '')}"
        for i, t in enumerate(topics, start=1)
    )
    content = (
        f"### 🗓️ 下周 {len(topics)} 天自动选题日历已就绪\n"
        f"> **配比**：{plan_desc}\n"
        f"> **文件**：`{out_path}`\n\n"
        f"{items_md}\n\n"
        f"请人工 1 分钟审核，确认后直接用于每日草稿生成。"
    )
    body = json.dumps(
        {"msgtype": "markdown", "markdown": {"content": content}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except (urllib.error.URLError, OSError):
        return False


def run_weekly_planner(
    *,
    sources_path: Path,
    out_path: Path = Path("drafts/weekly_topics.json"),
    days: int = 7,
    dry_run: bool = False,
    notify_wecom: bool = False,
) -> dict[str, Any]:
    sources_data = json.loads(sources_path.read_text(encoding="utf-8"))
    brand = sources_data.get("brand") or {}
    keywords = sources_data.get("niche_keywords") or []
    bucket_plan = allocate_buckets(days)

    if dry_run:
        hot_items = filter_hot_items(DEFAULT_MOCK_HOT_TRENDS, keywords=keywords, limit=8)
        topics = build_dry_run_topics(sources_data, bucket_plan, hot_items)
    else:
        hot_items = fetch_public_hot_trends(
            sources_data.get("hot_feeds") or [],
            keywords=keywords,
            timeout_s=8,
            limit=8,
        )
        sys_prompt, usr_prompt = build_weekly_prompts(sources_data, bucket_plan, hot_items, days)
        topics = call_deepseek_weekly(sys_prompt, usr_prompt)

    generated_at = dt.datetime.now(dt.timezone.utc).isoformat()
    output_obj = {
        "brand": brand,
        "generated_at": generated_at,
        "bucket_plan": bucket_plan,
        "topics": topics,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(output_obj, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    plan_md_path = out_path.parent / "weekly_plan.md"
    plan_md_path.write_text(
        render_weekly_plan_md(topics, bucket_plan, generated_at, dry_run=dry_run),
        encoding="utf-8",
    )

    wecom_sent = False
    if notify_wecom and not dry_run:
        wecom_sent = send_wecom_weekly_plan(out_path, topics, bucket_plan)

    return {
        "out_path": str(out_path),
        "plan_md_path": str(plan_md_path),
        "days": len(topics),
        "bucket_plan": bucket_plan,
        "hot_matched": len(hot_items),
        "wecom_sent": wecom_sent,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a 7-day 3:3:2:2 weekly topics.json compatible with generate_daily_drafts.py."
    )
    parser.add_argument(
        "--sources",
        default="content/topic_sources.example.json",
        help="Path to topic sources JSON file",
    )
    parser.add_argument(
        "--out",
        default="drafts/weekly_topics.json",
        help="Output path for generated weekly topics JSON",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="Number of daily topics to generate (default: 7, must be >= 1)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Offline mode using built-in mock trends (no network calls)",
    )
    parser.add_argument(
        "--notify-wecom",
        action="store_true",
        help="Send weekly topic calendar markdown to WeCom (ignored in --dry-run)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.days < 1:
        print("[SG-14] ERROR: --days must be >= 1", file=sys.stderr)
        return 2
    res = run_weekly_planner(
        sources_path=Path(args.sources),
        out_path=Path(args.out),
        days=args.days,
        dry_run=args.dry_run,
        notify_wecom=args.notify_wecom,
    )
    print(
        f"[SG-14] Generated weekly topics: {res['out_path']} "
        f"(days={res['days']}, plan={res['bucket_plan']}, wecom_sent={res['wecom_sent']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
